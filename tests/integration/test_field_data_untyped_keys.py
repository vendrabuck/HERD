"""A stored field value whose key the template no longer defines, through the gateway.

INV-RED-4: an admin renames a device template's `password` field; the device still
stores its value under the old key, and the non-admin read of the device (inventory
asking auth for the reader's groups) masks it as `********`, while the admin read
returns it. INV-FIELD-1: the admin's update that sends the field data back unchanged
keeps the key, and one that leaves it out removes it.
"""

import uuid

import pytest

from ._device_teardown import delete_device_checked

pytestmark = pytest.mark.asyncio


def _sections(password_key: str) -> list[dict]:
    return [
        {
            "name": "Access",
            "fields": [
                {"key": password_key, "label": "Password", "type": "password"},
                {"key": "host", "label": "Host", "type": "string"},
            ],
        }
    ]


async def test_a_renamed_password_field_keeps_the_stored_value_masked_for_a_non_admin(
    admin_client, user_client, mgmt_driver
):
    suffix = uuid.uuid4().hex[:8]
    template_id = device_id = user_group_id = device_group_id = None
    try:
        tpl = await admin_client.post(
            "/inventory/templates",
            json={
                "name": f"int-untyped-{suffix}",
                "template_type": "device",
                "driver_id": mgmt_driver["id"],
                "vendor": "IntegrationVendor",
                "model": "IntegrationModel",
                "sections": _sections("password"),
            },
        )
        tpl.raise_for_status()
        template_id = tpl.json()["id"]
        dev = await admin_client.post(
            "/inventory/devices",
            json={
                "name": f"int-untyped-{suffix}",
                "template_id": template_id,
                "topology_type": "PHYSICAL",
                "field_data": {"password": f"kept-{suffix}", "host": "10.0.0.9"},
            },
        )
        dev.raise_for_status()
        device_id = dev.json()["id"]

        me = await user_client.get("/auth/me")
        me.raise_for_status()
        ug = await admin_client.post(
            "/auth/groups", json={"name": f"int-untyped-ug-{suffix}", "description": "untyped"}
        )
        ug.raise_for_status()
        user_group_id = ug.json()["id"]
        (
            await admin_client.post(
                f"/auth/groups/{user_group_id}/members/bulk", json={"user_ids": [me.json()["id"]]}
            )
        ).raise_for_status()
        dg = await admin_client.post(
            "/inventory/device-groups",
            json={"name": f"int-untyped-dg-{suffix}", "description": "untyped"},
        )
        dg.raise_for_status()
        device_group_id = dg.json()["id"]
        (
            await admin_client.post(
                f"/inventory/device-groups/{device_group_id}/devices/bulk",
                json={"device_ids": [device_id]},
            )
        ).raise_for_status()
        (
            await admin_client.post(
                f"/inventory/device-groups/{device_group_id}/permissions/bulk",
                json={"user_group_ids": [user_group_id]},
            )
        ).raise_for_status()

        renamed = await admin_client.put(
            f"/inventory/templates/{template_id}", json={"sections": _sections("admin_password")}
        )
        renamed.raise_for_status()

        user_read = await user_client.get(f"/inventory/devices/{device_id}")
        assert user_read.status_code == 200, user_read.text
        assert user_read.json()["field_data"] == {"password": "********", "host": "10.0.0.9"}
        batch = await user_client.post("/inventory/devices/batch", json={"device_ids": [device_id]})
        assert batch.status_code == 200, batch.text
        assert batch.json()["items"][0]["field_data"]["password"] == "********"

        admin_read = await admin_client.get(f"/inventory/devices/{device_id}")
        stored = admin_read.json()["field_data"]
        assert stored == {"password": f"kept-{suffix}", "host": "10.0.0.9"}

        kept = await admin_client.put(
            f"/inventory/devices/{device_id}",
            json={"field_data": {**stored, "host": "10.0.0.10"}},
        )
        assert kept.status_code == 200, kept.text
        assert kept.json()["field_data"]["password"] == f"kept-{suffix}"
        removed = await admin_client.put(
            f"/inventory/devices/{device_id}", json={"field_data": {"host": "10.0.0.10"}}
        )
        assert removed.status_code == 200, removed.text
        assert removed.json()["field_data"] == {"host": "10.0.0.10"}
    finally:
        if device_id:
            await delete_device_checked(admin_client, device_id)
        for url in (
            f"/inventory/device-groups/{device_group_id}" if device_group_id else None,
            f"/auth/groups/{user_group_id}" if user_group_id else None,
            f"/inventory/templates/{template_id}" if template_id else None,
        ):
            if url:
                try:
                    await admin_client.delete(url)
                except Exception:
                    pass
