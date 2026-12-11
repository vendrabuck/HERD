"""POST /api/ai/generate with a window, through the gateway, on the AI mock stack (issue #1948).

The planner resolves devices for the window the user will book, by reservations'
own `POST /availability` (AI-GEN-18, AI-RESOLVE-16): a device a future booking holds
over the window is neither counted nor picked, though its status now is AVAILABLE
(a PENDING reservation holds nothing in inventory until it starts, RES-HOLD-1).

The scripted mock proposes one device of the first template, in sorted order, whose
summary line shows a device available. The test's template is named
`000-int-ai-window-<hex>` so it sorts before the seeded templates; with both of its
devices free it is that first template, and the resolver then picks among its free
devices, trying them in inventory order (AI-RESOLVE-16). The test books the device
inventory lists FIRST, so a planner that ignored the window would pick the booked
one, and over a window that starts where the hold ends it expects that first device
back, so a planner that read the hold as a closed interval would not pick it. A
leftover template of the same prefix from an interrupted run, with an available
device, could sort first and fail the template assertion; teardown deletes the
template.

Teardown follows the contract (docs/specs/TESTING.md): the reservations are
cancelled first, then the devices through `delete_devices_checked`, then the template.

A window a create would refuse is refused by the generate route itself, with the
create's sentence and before anything is read (AI-GEN-1); that test creates nothing.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from _ai_helpers import require_ai_mock

from ._device_teardown import delete_devices_checked

pytestmark = pytest.mark.asyncio


async def _generate(base_url: str, token: str, start: datetime, end: datetime) -> httpx.Response:
    async with httpx.AsyncClient(verify=False, timeout=60.0) as client:
        return await client.post(
            f"{base_url}/ai/generate",
            data={
                "prompt": "one device for the window",
                "start_time": start.isoformat(),
                "end_time": end.isoformat(),
            },
            headers={"Authorization": f"Bearer {token}"},
        )


async def test_generate_for_a_window_skips_a_device_a_future_booking_holds(
    admin_client, base_url, admin_token, mgmt_driver
):
    require_ai_mock()
    suffix = uuid.uuid4().hex[:8]
    template_resp = await admin_client.post(
        "/inventory/templates",
        json={
            "name": f"000-int-ai-window-{suffix}",
            "template_type": "device",
            "driver_id": mgmt_driver["id"],
            # A device template needs both (inventory's TemplateCreate refuses it
            # without either); the conftest seed template sends the same pair.
            "vendor": "IntegrationVendor",
            "model": "IntegrationModel",
            "sections": [
                {
                    "name": "General",
                    "fields": [{"key": "model", "label": "Model", "type": "string"}],
                }
            ],
        },
    )
    assert template_resp.status_code == 201, template_resp.text
    template = template_resp.json()
    device_ids: list[str] = []
    reservation_ids: list[str] = []
    try:
        for index in range(2):
            device_resp = await admin_client.post(
                "/inventory/devices",
                json={
                    "name": f"int-ai-window-{suffix}-{index}",
                    "template_id": template["id"],
                    "topology_type": "PHYSICAL",
                    "status": "AVAILABLE",
                    "field_data": {"model": "test"},
                },
            )
            assert device_resp.status_code == 201, device_resp.text
            device_ids.append(device_resp.json()["id"])
        # The order the planner reads the template's devices in: the same listing,
        # newest first (AI-RESOLVE-16 tries candidates in inventory order).
        listed = await admin_client.get(
            "/inventory/devices", params={"template_id": template["id"], "dut_only": "true"}
        )
        assert listed.status_code == 200, listed.text
        booked, other = [d["id"] for d in listed.json()["items"]]
        assert {booked, other} == set(device_ids), listed.json()

        start = (datetime.now(timezone.utc) + timedelta(days=3)).replace(microsecond=0)
        end = start + timedelta(hours=4)
        hold = await admin_client.post(
            "/reservations/",
            json={
                "device_ids": [booked],
                "purpose": "int ai window hold",
                "start_time": start.isoformat(),
                "end_time": end.isoformat(),
            },
        )
        assert hold.status_code in (200, 201), hold.text
        reservation_ids.append(hold.json()["id"])
        assert hold.json()["status"] == "PENDING", hold.json()

        # Over the held window only the other device may be picked.
        resp = await _generate(base_url, admin_token, start, end)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert [(d["template_name"], d["device"]["id"]) for d in body["devices"]] == [
            (template["name"], other)
        ]
        assert body["window"] == {
            "start_time": start.isoformat().replace("+00:00", "Z"),
            "end_time": end.isoformat().replace("+00:00", "Z"),
        }

        # A window that starts where the hold ends is free for both (half-open), so
        # the first device inventory lists, the booked one, is picked again.
        later = await _generate(base_url, admin_token, end, end + timedelta(hours=2))
        assert later.status_code == 200, later.text
        assert [(d["template_name"], d["device"]["id"]) for d in later.json()["devices"]] == [
            (template["name"], booked)
        ]

        # With both held over the window, neither is offered: the template's line
        # shows none available, so whatever the mock proposes is not one of them.
        second = await admin_client.post(
            "/reservations/",
            json={
                "device_ids": [other],
                "purpose": "int ai window hold 2",
                "start_time": start.isoformat(),
                "end_time": end.isoformat(),
            },
        )
        assert second.status_code in (200, 201), second.text
        reservation_ids.append(second.json()["id"])
        both = await _generate(base_url, admin_token, start, end)
        if both.status_code == 200:
            picked = {d["device"]["id"] for d in both.json()["devices"]}
            assert picked.isdisjoint({booked, other}), both.json()
        else:
            assert both.status_code == 409, both.text
    finally:
        try:
            for reservation_id in reservation_ids:
                await admin_client.delete(f"/reservations/{reservation_id}")
        finally:
            try:
                await delete_devices_checked(admin_client, device_ids)
            finally:
                await admin_client.delete(f"/inventory/templates/{template['id']}")


async def test_generate_refuses_a_window_longer_than_the_duration_cap(base_url, admin_token):
    """The cap is the one the running ai-orchestrator judges by, read from its own
    `GET /ai/status` `generation_window` (AI-GEN-1), not from this process's
    environment, so a stack whose `.env` sets another cap reads its own: one second
    over it is a 422 with the create's sentence, on any stack, since the check runs
    before the provider gate."""
    async with httpx.AsyncClient(verify=False, timeout=10.0) as client:
        status = await client.get(f"{base_url}/ai/status")
    assert status.status_code == 200, status.text
    cap = status.json()["generation_window"]["max_duration_seconds"]
    assert type(cap) is int and cap >= 0, status.json()
    if cap == 0:
        pytest.skip("max_duration_seconds is 0 on this stack: no cap")
    start = (datetime.now(timezone.utc) + timedelta(days=1)).replace(microsecond=0)
    resp = await _generate(base_url, admin_token, start, start + timedelta(seconds=cap + 1))
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"] == f"reservation duration exceeds the maximum of {cap}s"
