"""A template's description is cleared through the gateway (issue #1654).

The template editor sends `"description": null` for a blank description; the
inventory update writes the null, and every later read answers it. An explicit null
on a NOT NULL field is refused by name before any database work, and the stored
template is unchanged. Runs against a live stack through the gateway.
"""

import uuid

import pytest

pytestmark = pytest.mark.asyncio


def _port_template(name: str) -> dict:
    # A port template needs no driver, so this test owns every object it makes.
    return {
        "name": name,
        "template_type": "port",
        "description": "Uplink optics",
        "sections": [
            {"name": "General", "fields": [{"key": "speed", "label": "Speed", "type": "string"}]}
        ],
    }


async def test_template_description_cleared_with_null_reads_back_null(admin_client):
    name = f"int-1654-desc-{uuid.uuid4().hex[:8]}"
    created = await admin_client.post("/inventory/templates", json=_port_template(name))
    assert created.status_code == 201, created.text
    template_id = created.json()["id"]
    try:
        kept = await admin_client.put(
            f"/inventory/templates/{template_id}", json={"name": f"{name}-renamed"}
        )
        assert kept.status_code == 200, kept.text
        assert kept.json()["description"] == "Uplink optics"

        cleared = await admin_client.put(
            f"/inventory/templates/{template_id}", json={"description": None}
        )
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["description"] is None

        read = await admin_client.get(f"/inventory/templates/{template_id}")
        assert read.status_code == 200, read.text
        assert read.json()["description"] is None
        assert read.json()["name"] == f"{name}-renamed"

        refused = await admin_client.put(
            f"/inventory/templates/{template_id}", json={"sections": None}
        )
        assert refused.status_code == 422, refused.text
        assert [(e["loc"], e["msg"]) for e in refused.json()["detail"]] == [
            (
                ["body", "sections"],
                "Value error, sections cannot be null; omit the field to leave it unchanged",
            )
        ]
        after = await admin_client.get(f"/inventory/templates/{template_id}")
        assert after.json()["sections"] == read.json()["sections"]
    finally:
        await admin_client.delete(f"/inventory/templates/{template_id}")
