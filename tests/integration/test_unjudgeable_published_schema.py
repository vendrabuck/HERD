"""A driver whose published config schema the schema library cannot judge with, against
a running stack (issue #1923, CFG-SCHEMA-5).

The driver's `config_schema()` returns a schema whose `$ref` points back at itself, so
judging any config with it recurses without end. Inventory's config-version create
reads it through execution's internal config-schema route, and execution's `configure`
reads it from the driver cache; both read it as an unusable published schema and judge
with the registry's Management schema instead: a config the registry takes is stored
and applied, one it refuses answers the registry's 422. Before the fix inventory
answered 500 and the configure ended FAILED with `execution failed: RecursionError`.
"""

from __future__ import annotations

import io
import tarfile
import uuid

import pytest

from ._device_teardown import delete_device_checked

pytestmark = pytest.mark.asyncio

# What the driver publishes, and what inventory's schema proxy must answer for it.
CYCLIC_SCHEMA = {"title": "cyclic", "$ref": "#"}

_CYCLIC_SCHEMA_DRIVER = """
class Driver:
    def __init__(self, context):
        self.context = context

    def login(self):
        return {"success": True}

    def logout(self):
        return {"success": True}

    def configure(self, **kwargs):
        return {"success": True}

    def backup(self):
        return {"success": True}

    def status(self):
        return {"reachable": True}

    @classmethod
    def config_schema(cls):
        return {"title": "cyclic", "$ref": "#"}
"""


def _tarball() -> bytes:
    data = _CYCLIC_SCHEMA_DRIVER.encode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo("driver.py")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


@pytest.fixture
async def cyclic_schema_device(admin_client):
    upload = await admin_client.post(
        "/inventory/drivers",
        files={"file": ("cyclic_schema.tar.gz", _tarball(), "application/gzip")},
        data={
            "name": f"int-cyclic-schema-{uuid.uuid4().hex[:8]}",
            "connection_type": "Management",
            "description": "integration: a config schema whose $ref points at itself",
        },
    )
    assert upload.status_code == 201, upload.text
    driver = upload.json()
    template = None
    device = None
    try:
        tpl = await admin_client.post(
            "/inventory/templates",
            json={
                "name": f"int-cyclic-schema-tpl-{uuid.uuid4().hex[:8]}",
                "template_type": "device",
                "driver_id": driver["id"],
                "vendor": "Integration",
                "model": "CyclicSchema",
                "sections": [
                    {
                        "name": "General",
                        "fields": [{"key": "model", "label": "Model", "type": "string"}],
                    }
                ],
            },
        )
        assert tpl.status_code == 201, tpl.text
        template = tpl.json()
        dev = await admin_client.post(
            "/inventory/devices",
            json={
                "name": f"int-cyclic-schema-dev-{uuid.uuid4().hex[:8]}",
                "template_id": template["id"],
                "topology_type": "PHYSICAL",
                "status": "AVAILABLE",
                "field_data": {"model": "test"},
            },
        )
        assert dev.status_code == 201, dev.text
        device = dev.json()
        yield device, driver
    finally:
        # Devices before their template, the template before its driver; deleting
        # the device also removes its versions (CFG-VER-15). The template and driver
        # deletes sit in a nested `finally`, so a refused device delete does not skip
        # them (docs/specs/TESTING.md, "Teardown contract").
        try:
            if device is not None:
                await delete_device_checked(admin_client, device["id"])
        finally:
            if template is not None:
                await admin_client.delete(f"/inventory/templates/{template['id']}")
            await admin_client.delete(f"/inventory/drivers/{driver['id']}")


async def test_a_cyclic_published_schema_is_answered_by_the_registry(
    admin_client, cyclic_schema_device
):
    device, driver = cyclic_schema_device

    # The schema is read before any write: inventory's proxy answers the driver's own
    # cyclic schema with `source` `driver`, so the 201 and 422 below come from the
    # fallback after a schema that was read, not from a read that failed open (a cold
    # driver load past inventory's 10 s config-schema timeout answers the registry
    # here too). Inventory memoizes the answer for 30 s per driver and SHA256
    # (CFG-SCHEMA-8), so the writes right below judge with this read.
    schema = await admin_client.get(f"/inventory/drivers/{driver['id']}/config-schema")
    assert schema.status_code == 200, schema.text
    body = schema.json()
    assert (body["driver_id"], body["connection_type"], body["source"], body["schema"]) == (
        driver["id"],
        "Management",
        "driver",
        CYCLIC_SCHEMA,
    )

    refusal = {
        "detail": f"device '{device['name']}': config failed schema validation at the top "
        "level: does not allow the field 'bogus'"
    }

    taken = await admin_client.post(
        f"/inventory/devices/{device['id']}/config-versions", json={"config": {"vlan": 10}}
    )
    assert taken.status_code == 201, taken.text
    refused = await admin_client.post(
        f"/inventory/devices/{device['id']}/config-versions", json={"config": {"bogus": 1}}
    )
    assert (refused.status_code, refused.json()) == (422, refusal)

    run = await admin_client.post(
        "/execution/execute",
        json={
            "device_id": device["id"],
            "action": "configure",
            "user_id": str(uuid.uuid4()),
            "method_kwargs": {"hostname": "mgmt"},
        },
        timeout=90.0,
    )
    assert run.status_code == 201, run.text
    assert (run.json()["status"], run.json()["error"]) == ("SUCCESS", None)
    refused_run = await admin_client.post(
        "/execution/execute",
        json={
            "device_id": device["id"],
            "action": "configure",
            "user_id": str(uuid.uuid4()),
            "method_kwargs": {"bogus": 1},
        },
    )
    assert (refused_run.status_code, refused_run.json()) == (422, refusal)
