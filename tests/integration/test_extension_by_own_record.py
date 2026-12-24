"""A regular user gives a later end to their reservation while a device it holds is
hidden from them and booked by someone else inside the added span, on a running stack
(RES-PATCH-4, RES-CONFLICT-6).

The device's own record decides. A shared one is no reason to refuse. An exclusive one
is: 409 with the usual sentence and one entry for the device, in the shape
RES-CONFLICT-6 gives for the person who asks.

Teardown contract (docs/specs/TESTING.md): both reservations are cancelled, then the
groups go, then the device, then its template.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from ._device_teardown import delete_device_checked

pytestmark = pytest.mark.asyncio

GROUPS = "/inventory/device-groups"
H = timedelta(hours=1)


def _instant(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


@pytest.fixture(params=[False, True], ids=["shared", "exclusive"])
async def held_hidden_and_booked(request, admin_client, user_client, mgmt_driver):
    """(exclusive, device id, the regular user's ACTIVE reservation of it, the admin's
    booking of it that starts an hour after that one ends)."""
    exclusive = request.param
    suffix = uuid.uuid4().hex[:8]
    user_id = (await user_client.get("/auth/me")).json()["id"]
    undo: list[tuple] = []

    async def made(client, path: str, body: dict, delete_path: str | None = None) -> dict:
        resp = await client.post(path, json=body)
        assert resp.status_code // 100 == 2, f"{path}: {resp.status_code} {resp.text}"
        answer = resp.json() if resp.content else {}
        if delete_path:
            undo.append((client, f"{delete_path}/{answer['id']}"))
        return answer

    async def book(client, device_id: str, start: datetime, end: datetime) -> dict:
        window = {"start_time": start.isoformat(), "end_time": end.isoformat()}
        body = {"device_ids": [device_id], "purpose": f"own record {suffix}", **window}
        return await made(client, "/reservations/", body, "/reservations")

    template = await made(
        admin_client,
        "/inventory/templates",
        {
            "name": f"int-own-record-{suffix}",
            "template_type": "device",
            "driver_id": mgmt_driver["id"],
            "vendor": "IntegrationVendor",
            "model": "IntegrationModel",
            "sections": [{"name": "General", "fields": []}],
            "exclusive": exclusive,
        },
    )
    device_id = None
    try:
        device_id = (
            await made(
                admin_client,
                "/inventory/devices",
                {
                    "name": f"int-own-record-{suffix}",
                    "template_id": template["id"],
                    "topology_type": "PHYSICAL",
                },
            )
        )["id"]
        users = (
            await made(
                admin_client, "/auth/groups", {"name": f"int-own-ug-{suffix}"}, "/auth/groups"
            )
        )["id"]
        await made(admin_client, f"/auth/groups/{users}/members/bulk", {"user_ids": [user_id]})
        shown = (await made(admin_client, GROUPS, {"name": f"int-own-dg-{suffix}"}, GROUPS))["id"]
        await made(admin_client, f"{GROUPS}/{shown}/devices/bulk", {"device_ids": [device_id]})
        await made(admin_client, f"{GROUPS}/{shown}/permissions/bulk", {"user_group_ids": [users]})

        now = datetime.now(timezone.utc)
        mine = await book(user_client, device_id, now, now + H)
        assert mine["status"] == "ACTIVE", mine

        hidden = await admin_client.delete(f"{GROUPS}/{shown}")
        assert hidden.status_code == 204, hidden.text
        undo.remove((admin_client, f"{GROUPS}/{shown}"))
        assert (await user_client.get(f"/inventory/devices/{device_id}")).status_code == 404

        theirs = await book(admin_client, device_id, now + 2 * H, now + 3 * H)
        assert theirs["status"] == "PENDING", theirs
        yield exclusive, device_id, mine, theirs
    finally:
        for client, path in reversed(undo):
            await client.delete(path)
        try:
            if device_id is not None:
                await delete_device_checked(admin_client, device_id)
        finally:
            await admin_client.delete(f"/inventory/templates/{template['id']}")


@pytest.mark.timeout(90)
async def test_a_later_end_is_judged_by_the_held_devices_own_record(
    admin_client, user_client, held_hidden_and_booked
):
    exclusive, device_id, mine, theirs = held_hidden_and_booked
    path = f"/reservations/{mine['id']}"
    later = (_instant(mine["end_time"]) + 3 * H).isoformat()
    window = {"start_time": mine["end_time"], "end_time": later}
    # Availability and the calendar answer their own rules about the hidden device.
    asked = await user_client.post(
        "/reservations/availability", json={"device_ids": [device_id], **window}
    )
    assert asked.status_code == 403, asked.text
    calendar = await user_client.get(
        "/reservations/calendar",
        params={"range_start": mine["start_time"], "range_end": later, "device_id": device_id},
    )
    assert (calendar.status_code, calendar.json()) == (200, [])

    resp = await user_client.patch(path, json={"end_time": later})
    stored = _instant((await user_client.get(path)).json()["end_time"])
    if not exclusive:
        assert resp.status_code == 200, resp.text
        assert stored == _instant(later)
        return
    sentence = f"Time conflict: devices ['{device_id}'] already reserved in the extended window"
    assert (resp.status_code, resp.json()) == (
        409,
        {"detail": sentence, "conflicts": [{"device_id": device_id}]},
    )
    assert stored == _instant(mine["end_time"])

    as_admin = await admin_client.patch(path, json={"end_time": later})
    assert as_admin.status_code == 409, as_admin.text
    assert as_admin.json()["detail"] == sentence
    [entry] = as_admin.json()["conflicts"]
    assert (entry["device_id"], entry["free_at_is_lower_bound"]) == (device_id, False)
    assert _instant(entry["free_at"]) == _instant(theirs["end_time"])
    [run] = entry["busy"]
    assert _instant(run["start_time"]) == _instant(theirs["start_time"])
    assert _instant(run["end_time"]) == _instant(theirs["end_time"])
