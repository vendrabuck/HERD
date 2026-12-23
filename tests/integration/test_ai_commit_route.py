"""Integration coverage for POST /api/ai/commit.

The commit endpoint writes proposals to inventory + cabling + reservations.
It does NOT call an LLM, so it does not gate on ai_is_configured(). It does
require a valid bearer token. These tests pin the auth and validation
contract without depending on the live AI provider being configured.

The full happy-path commit flow (generate -> commit -> resulting topology
and reservation) is intentionally NOT covered here; that path requires a
configured AI provider and is exercised end-to-end in test_ai_status.py's
generate-succeeds test. This file rounds out the negative-path coverage
which has been missing from the integration tier entirely.

test_commit_with_element_attachment_produces_valid_topology (issue #632) IS
a happy-path test, but it needs no LLM: it posts a CommitRequest directly
(the shape an accepted AI proposal would build), so it belongs here rather
than in test_ai_status.py's generate-gated tier.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from ._device_teardown import delete_port_checked
from ._topology_teardown import delete_topology_checked

pytestmark = pytest.mark.asyncio


async def test_commit_requires_auth(base_url):
    """No bearer token: 401 (or 403), regardless of body validity."""
    now = datetime.now(timezone.utc)
    body = {
        "topology_name": "noop",
        "start_time": now.isoformat(),
        "end_time": (now + timedelta(hours=1)).isoformat(),
        "devices": [],
        "edges": [],
    }
    async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
        resp = await client.post(f"{base_url}/ai/commit", json=body)
    assert resp.status_code in (401, 403), (
        f"expected 401/403 without auth, got {resp.status_code}: {resp.text}"
    )


async def test_commit_empty_devices_rejected(base_url, user_token):
    """The schema enforces devices is non-empty; the validator returns 422."""
    now = datetime.now(timezone.utc)
    body = {
        "topology_name": "empty-proposal",
        "start_time": now.isoformat(),
        "end_time": (now + timedelta(hours=1)).isoformat(),
        "devices": [],
        "edges": [],
    }
    async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
        resp = await client.post(
            f"{base_url}/ai/commit",
            json=body,
            headers={"Authorization": f"Bearer {user_token}"},
        )
    assert resp.status_code == 422, f"expected 422 for empty devices, got {resp.status_code}"


async def test_commit_end_before_start_rejected(base_url, user_token):
    """end_time must be after start_time; validator returns 422."""
    now = datetime.now(timezone.utc)
    body = {
        "topology_name": "bad-window",
        "start_time": now.isoformat(),
        "end_time": (now - timedelta(hours=1)).isoformat(),
        "devices": [{"role": "dut", "device_id": "00000000-0000-0000-0000-000000000000"}],
        "edges": [],
    }
    async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
        resp = await client.post(
            f"{base_url}/ai/commit",
            json=body,
            headers={"Authorization": f"Bearer {user_token}"},
        )
    assert resp.status_code == 422, (
        f"expected 422 for end<=start, got {resp.status_code}: {resp.text}"
    )


async def test_commit_missing_topology_name_rejected(base_url, user_token):
    """topology_name is required (min_length=1)."""
    now = datetime.now(timezone.utc)
    body = {
        # topology_name omitted
        "start_time": now.isoformat(),
        "end_time": (now + timedelta(hours=1)).isoformat(),
        "devices": [{"role": "dut", "device_id": "00000000-0000-0000-0000-000000000000"}],
        "edges": [],
    }
    async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
        resp = await client.post(
            f"{base_url}/ai/commit",
            json=body,
            headers={"Authorization": f"Bearer {user_token}"},
        )
    assert resp.status_code == 422, (
        f"expected 422 for missing topology_name, got {resp.status_code}: {resp.text}"
    )


async def test_commit_does_not_gate_on_ai_provider(
    admin_client, base_url, user_token, visible_fresh_device
):
    """The commit endpoint is data-only; whether or not the AI provider is
    configured (the CI, nightly, and gate stacks run the AI mock, issue #1408), an
    authenticated caller's valid proposal commits: 200 with the topology and reservation
    ids.

    Issue #1147: this used to assert only "not 503", which a commit refused for
    any other reason (or a crash answering 500) also satisfied. The device is
    visible to the caller, so the expected answer is the success itself.
    """
    now = datetime.now(timezone.utc)
    body = {
        "topology_name": f"int-commit-probe-{uuid.uuid4().hex[:8]}",
        "purpose": "commit-gate integration probe",
        "start_time": now.isoformat(),
        "end_time": (now + timedelta(hours=1)).isoformat(),
        "devices": [
            {"role": "dut", "device_id": visible_fresh_device["id"]},
        ],
        "edges": [],
        "apply_configs": False,
    }
    topology_id: str | None = None
    reservation_id: str | None = None
    try:
        async with httpx.AsyncClient(verify=False, timeout=30.0) as client:
            resp = await client.post(
                f"{base_url}/ai/commit",
                json=body,
                headers={"Authorization": f"Bearer {user_token}"},
            )
        assert resp.status_code == 200, f"commit failed: {resp.status_code}: {resp.text}"
        result = resp.json()
        topology_id = result["topology_id"]
        reservation_id = result["reservation_id"]
        assert result["config_results"] == [], result

        # Read back with the committing user's own token: reservations' caller-token
        # GET /{id} answers only the caller's own reservation, admins included.
        async with httpx.AsyncClient(
            base_url=base_url,
            verify=False,
            headers={"Authorization": f"Bearer {user_token}"},
            timeout=30.0,
        ) as uclient:
            booked = await uclient.get(f"/reservations/{reservation_id}")
        assert booked.status_code == 200, booked.text
        assert booked.json()["device_ids"] == [visible_fresh_device["id"]], booked.json()
    finally:
        if reservation_id:
            await admin_client.delete(f"/reservations/{reservation_id}")
        if topology_id:
            await delete_topology_checked(admin_client, topology_id)


async def test_commit_with_element_attachment_produces_valid_topology(
    admin_client, base_url, user_token, visible_fresh_device
):
    """A CommitRequest carrying one network element and a device-to-element
    edge (issue #632) commits a topology whose canvas_data holds the
    networkElementNode and an attachment edge with a real, non-empty
    source_port_name (D2: the committer picks the device's port), and the
    topology validator reports it valid with no invalid edges (ADR 0012:
    element edges bypass pathfinding entirely, so nothing to fail).
    """
    suffix = uuid.uuid4().hex[:8]

    # A real inventory port on the device: the committer fetches
    # GET /devices/{id}/ports to pick the attachment's device-side port, and
    # a device with zero ports would have the edge silently skipped.
    port_template_resp = await admin_client.post(
        "/inventory/templates",
        json={
            "name": f"int-ai-port-tpl-{suffix}",
            "template_type": "port",
            "sections": [
                {
                    "name": "General",
                    "fields": [{"key": "note", "label": "Note", "type": "string"}],
                }
            ],
        },
    )
    assert port_template_resp.status_code == 201, port_template_resp.text
    port_template_id = port_template_resp.json()["id"]

    port_resp = await admin_client.post(
        f"/inventory/devices/{visible_fresh_device['id']}/ports",
        json={"name": "eth0", "template_id": port_template_id, "field_data": {}},
    )
    assert port_resp.status_code == 201, port_resp.text
    port_id = port_resp.json()["id"]

    now = datetime.now(timezone.utc)
    body = {
        "topology_name": f"int-ai-element-{suffix}",
        "purpose": "ai element attachment integration probe",
        "start_time": now.isoformat(),
        "end_time": (now + timedelta(hours=1)).isoformat(),
        "devices": [{"role": "dut", "device_id": visible_fresh_device["id"]}],
        "elements": [
            {
                "role": "mgmt-seg",
                "element_type": "vlan_segment",
                "label": "Mgmt VLAN",
                "attrs": {"vlan_id": 100},
            }
        ],
        "edges": [{"source_role": "dut", "target_role": "mgmt-seg", "layer": "L2"}],
        "apply_configs": False,
    }

    topology_id: str | None = None
    reservation_id: str | None = None
    try:
        async with httpx.AsyncClient(verify=False, timeout=30.0) as client:
            resp = await client.post(
                f"{base_url}/ai/commit",
                json=body,
                headers={"Authorization": f"Bearer {user_token}"},
            )
        assert resp.status_code == 200, f"commit failed: {resp.status_code}: {resp.text}"
        commit_result = resp.json()
        topology_id = commit_result["topology_id"]
        reservation_id = commit_result["reservation_id"]

        # Read the committed topology back and inspect canvas_data directly.
        topo_resp = await admin_client.get(f"/cabling/topologies/{topology_id}")
        assert topo_resp.status_code == 200, topo_resp.text
        canvas = topo_resp.json()["canvas_data"]

        element_nodes = [n for n in canvas["nodes"] if n["type"] == "networkElementNode"]
        device_nodes = [n for n in canvas["nodes"] if n["type"] == "deviceNode"]
        assert len(element_nodes) == 1, canvas
        assert len(device_nodes) == 1, canvas
        assert element_nodes[0]["data"]["element"]["element_type"] == "vlan_segment"

        assert len(canvas["edges"]) == 1, canvas
        edge = canvas["edges"][0]
        assert edge["source"] == device_nodes[0]["id"]
        assert edge["target"] == element_nodes[0]["id"]
        assert edge["data"].get("source_port_name"), "attachment edge must name a real port"
        assert edge["data"]["source_port_name"] == "eth0"

        # The user-facing validator (creator-or-admin gated) reports the
        # topology valid: the element attachment bypasses pathfinding
        # entirely (ADR 0012), so there is nothing for it to fail.
        async with httpx.AsyncClient(
            base_url=base_url,
            verify=False,
            headers={"Authorization": f"Bearer {user_token}"},
            timeout=30.0,
        ) as uclient:
            validate_resp = await uclient.post(f"/cabling/topologies/{topology_id}/validate")
        assert validate_resp.status_code == 200, validate_resp.text
        validation = validate_resp.json()
        assert validation["valid"] is True, validation
        assert validation["invalid_edges"] == []
    finally:
        if reservation_id:
            await admin_client.delete(f"/reservations/{reservation_id}")
        if topology_id:
            await delete_topology_checked(admin_client, topology_id)
        # The port must go before the template that defines it, or the
        # template delete 409s ("ports still reference it"); the device
        # itself (and this port, cascading) is cleaned up separately by the
        # fresh_device fixture behind visible_fresh_device.
        try:
            await delete_port_checked(admin_client, port_id)
        finally:
            await admin_client.delete(f"/inventory/templates/{port_template_id}")


async def test_commit_of_a_window_past_the_grace_leaves_no_topology(
    base_url, user_token, visible_fresh_device
):
    """Issue #2223: a start a day in the past is refused with reservations' sentence by the
    commit itself, so no topology of its name exists afterwards."""
    now = datetime.now(timezone.utc)
    topology_name = f"int-commit-past-{uuid.uuid4().hex[:8]}"
    async with httpx.AsyncClient(
        base_url=base_url,
        verify=False,
        headers={"Authorization": f"Bearer {user_token}"},
        timeout=30.0,
    ) as uclient:
        resp = await uclient.post(
            "/ai/commit",
            json={
                "topology_name": topology_name,
                "start_time": (now - timedelta(days=1)).isoformat(),
                "end_time": (now + timedelta(hours=1)).isoformat(),
                "devices": [{"role": "dut", "device_id": visible_fresh_device["id"]}],
                "edges": [],
            },
        )
        assert resp.status_code == 422, resp.text
        detail = resp.json()["detail"]
        assert isinstance(detail, str), detail
        assert detail.startswith("start_time is too far in the past (more than "), detail

        left = await uclient.get("/cabling/topologies", params={"search": topology_name})
        assert left.status_code == 200, left.text
        assert left.json()["total"] == 0, left.json()


async def test_commit_refused_for_a_booked_window_relays_the_conflict_list(
    admin_client, base_url, user_token, visible_fresh_device
):
    """Issue #2140: a regular user's commit that loses its device to another booking in
    the window answers reservations' 409 status with `{error: reservation_window_conflict,
    message, conflicts}`, each entry naming the device by id with when it is free again,
    so the dialog can name it from the proposal; the sentence stays in `message`. The
    topology the commit created is rolled back."""
    start = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=2)
    end = start + timedelta(hours=1)
    device_id = visible_fresh_device["id"]
    topology_name = f"int-commit-busy-{uuid.uuid4().hex[:8]}"
    held_id: str | None = None
    try:
        async with httpx.AsyncClient(
            base_url=base_url,
            verify=False,
            headers={"Authorization": f"Bearer {user_token}"},
            timeout=30.0,
        ) as uclient:
            held = await uclient.post(
                "/reservations/",
                json={
                    "device_ids": [device_id],
                    "purpose": "holds the window",
                    "start_time": start.isoformat(),
                    "end_time": end.isoformat(),
                },
            )
            assert held.status_code == 201, held.text
            held_id = held.json()["id"]

            resp = await uclient.post(
                "/ai/commit",
                json={
                    "topology_name": topology_name,
                    "purpose": "loses the window",
                    "start_time": start.isoformat(),
                    "end_time": end.isoformat(),
                    "devices": [{"role": "dut", "device_id": device_id}],
                    "edges": [],
                    "apply_configs": False,
                },
            )
            assert resp.status_code == 409, resp.text
            detail = resp.json()["detail"]
            assert detail["error"] == "reservation_window_conflict", detail
            message = detail["message"]
            assert message.startswith("Failed to create reservation: Time conflict"), detail
            assert [c["device_id"] for c in detail["conflicts"]] == [device_id], detail
            (entry,) = detail["conflicts"]
            assert set(entry) == {"device_id", "free_at", "free_at_is_lower_bound", "busy"}, entry
            assert isinstance(entry["free_at_is_lower_bound"], bool), entry
            assert entry["busy"], entry

            # The rollback deleted the topology the commit had created.
            left = await uclient.get("/cabling/topologies", params={"search": topology_name})
            assert left.status_code == 200, left.text
            assert left.json()["total"] == 0, left.json()
    finally:
        if held_id:
            await admin_client.delete(f"/reservations/{held_id}")
