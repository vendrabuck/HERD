"""Integration tests for the driver package lifecycle against a running HERD stack.

Covers the full cross-service flow: upload -> template references it ->
replace file -> delete blocked while referenced -> delete after template removed.
"""

import hashlib
import io
import json
import tarfile
import uuid

import pytest

from ._device_teardown import delete_device_checked

pytestmark = pytest.mark.asyncio


def _tarball(driver_py: bytes = b"class Driver:\n    pass\n") -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo("driver.py")
        info.size = len(driver_py)
        tf.addfile(info, io.BytesIO(driver_py))
    return buf.getvalue()


async def _upload_driver(client, name: str, connection_type: str = "Management") -> dict:
    files = {"file": ("driver.tar.gz", _tarball(), "application/gzip")}
    data = {"name": name, "connection_type": connection_type, "description": "integration"}
    resp = await client.post("/inventory/drivers", files=files, data=data)
    resp.raise_for_status()
    return resp.json()


async def _delete_driver(client, driver_id: str) -> int:
    resp = await client.delete(f"/inventory/drivers/{driver_id}")
    return resp.status_code


async def _create_template(client, driver_id: str, name: str) -> dict:
    body = {
        "name": name,
        "template_type": "device",
        "driver_id": driver_id,
        "vendor": "IntegrationVendor",
        "model": "IntegrationModel",
        "sections": [
            {
                "name": "General",
                "fields": [{"key": "model", "label": "Model", "type": "string"}],
            }
        ],
    }
    resp = await client.post("/inventory/templates", json=body)
    resp.raise_for_status()
    return resp.json()


async def _delete_template(client, template_id: str) -> int:
    resp = await client.delete(f"/inventory/templates/{template_id}")
    return resp.status_code


async def test_upload_driver_and_create_template_references_it(admin_client):
    """Uploaded driver can be referenced by a device template; the template
    exposes driver_name + connection_type."""
    suffix = uuid.uuid4().hex[:8]
    driver = await _upload_driver(admin_client, name=f"int-driver-{suffix}")
    template_id = None
    try:
        template = await _create_template(admin_client, driver["id"], f"int-tmpl-{suffix}")
        template_id = template["id"]
        assert template["driver_id"] == driver["id"]
        assert template["driver_name"] == driver["name"]
        assert template["connection_type"] == "Management"
    finally:
        if template_id:
            await _delete_template(admin_client, template_id)
        await _delete_driver(admin_client, driver["id"])


async def test_driver_delete_blocked_while_template_references_it(admin_client):
    """Deleting a driver with a referencing template returns 409; delete
    succeeds after the template is removed."""
    suffix = uuid.uuid4().hex[:8]
    driver = await _upload_driver(admin_client, name=f"int-driver-{suffix}")
    template = await _create_template(admin_client, driver["id"], f"int-tmpl-{suffix}")

    # While template exists, driver delete is blocked.
    blocked = await _delete_driver(admin_client, driver["id"])
    assert blocked == 409, f"expected 409, got {blocked}"

    # Remove template, then driver delete should succeed.
    assert await _delete_template(admin_client, template["id"]) == 204
    assert await _delete_driver(admin_client, driver["id"]) == 204


async def test_replace_driver_file_updates_sha256(admin_client):
    """PUT /drivers/{id}/file swaps the stored package and updates the sha256."""
    suffix = uuid.uuid4().hex[:8]
    driver = await _upload_driver(admin_client, name=f"int-driver-{suffix}")
    try:
        original_sha = driver["sha256"]
        # Upload a different package body so sha changes.
        new_body = _tarball(b"class Driver:\n    version = 2\n")
        files = {"file": ("driver.tar.gz", new_body, "application/gzip")}
        resp = await admin_client.put(f"/inventory/drivers/{driver['id']}/file", files=files)
        resp.raise_for_status()
        updated = resp.json()
        assert updated["sha256"] != original_sha
        assert updated["id"] == driver["id"]
    finally:
        await _delete_driver(admin_client, driver["id"])


def _versioned_driver(version: int) -> bytes:
    """A Management driver whose status names its own version."""
    return f"""
class Driver:
    def __init__(self, context):
        self.context = context

    def login(self):
        return {{"success": True}}

    def logout(self):
        return {{"success": True}}

    def configure(self, **kwargs):
        return {{"success": True}}

    def backup(self):
        return {{"success": True, "config": ""}}

    def status(self):
        return {{"version": {version}}}
""".encode()


async def _status_run(client, device_id: str) -> dict:
    resp = await client.post(
        "/execution/execute",
        json={"device_id": device_id, "action": "status", "user_id": str(uuid.uuid4())},
        timeout=90.0,
    )
    resp.raise_for_status()
    return resp.json()


async def test_a_run_after_a_driver_file_replace_runs_the_new_bytes(admin_client):
    """Issue #1821, CFG-LOAD-5: a file replace replaces execution's cache entry. A status
    run before the replace runs version 1 and records its SHA256; the run after it runs
    version 2 and records version 2's SHA256, each the SHA256 of the bytes uploaded.
    The digest check itself (CFG-LOAD-7) is pinned by the unit and functional suites:
    this run passes on a loader without it too."""
    suffix = uuid.uuid4().hex[:8]
    first, second = _tarball(_versioned_driver(1)), _tarball(_versioned_driver(2))
    files = {"file": ("driver.tar.gz", first, "application/gzip")}
    data = {"name": f"int-driver-{suffix}", "connection_type": "Management"}
    resp = await admin_client.post("/inventory/drivers", files=files, data=data)
    resp.raise_for_status()
    driver = resp.json()
    template_id = None
    device_id = None
    try:
        assert driver["sha256"] == hashlib.sha256(first).hexdigest()
        template_id = (await _create_template(admin_client, driver["id"], f"int-tmpl-{suffix}"))[
            "id"
        ]
        resp = await admin_client.post(
            "/inventory/devices",
            json={
                "name": f"int-replace-dev-{suffix}",
                "template_id": template_id,
                "topology_type": "PHYSICAL",
                "status": "AVAILABLE",
                "field_data": {"model": "replace"},
            },
        )
        resp.raise_for_status()
        device_id = resp.json()["id"]

        before = await _status_run(admin_client, device_id)
        assert (before["status"], json.loads(before["output"])) == ("SUCCESS", {"version": 1})
        assert before["driver_sha256"] == hashlib.sha256(first).hexdigest()

        files = {"file": ("driver.tar.gz", second, "application/gzip")}
        resp = await admin_client.put(f"/inventory/drivers/{driver['id']}/file", files=files)
        resp.raise_for_status()
        assert resp.json()["sha256"] == hashlib.sha256(second).hexdigest()

        after = await _status_run(admin_client, device_id)
        assert (after["status"], json.loads(after["output"])) == ("SUCCESS", {"version": 2})
        assert after["driver_sha256"] == hashlib.sha256(second).hexdigest()
    finally:
        try:
            if device_id:
                await delete_device_checked(admin_client, device_id)
        finally:
            if template_id:
                await _delete_template(admin_client, template_id)
            await _delete_driver(admin_client, driver["id"])


async def test_driver_upload_rejects_bad_extension(admin_client):
    """Uploading a .txt file is rejected (allowed: .zip, .tar.gz)."""
    files = {"file": ("driver.txt", b"not a real driver", "text/plain")}
    data = {"name": f"bad-ext-{uuid.uuid4().hex[:8]}", "connection_type": "Management"}
    resp = await admin_client.post("/inventory/drivers", files=files, data=data)
    assert resp.status_code in (400, 422)


async def test_driver_creation_requires_connection_type(admin_client):
    """POST /drivers without connection_type returns 422 (field is required)."""
    files = {"file": ("driver.tar.gz", _tarball(), "application/gzip")}
    data = {"name": f"no-ct-{uuid.uuid4().hex[:8]}"}
    resp = await admin_client.post("/inventory/drivers", files=files, data=data)
    assert resp.status_code == 422


async def test_a_template_may_not_add_a_field_key_the_driver_context_reserves(admin_client):
    """INV-TPL-5 (#1785) through the gateway: the inventory image refuses a reserved
    field key on create and on an update that adds one, naming the key."""
    suffix = uuid.uuid4().hex[:8]
    driver = await _upload_driver(admin_client, name=f"int-driver-{suffix}")
    template_id = None
    try:
        body = {
            "name": f"int-tmpl-{suffix}",
            "template_type": "device",
            "driver_id": driver["id"],
            "vendor": "IntegrationVendor",
            "model": "IntegrationModel",
            "sections": [
                {
                    "name": "General",
                    "fields": [{"key": "device_id", "label": "Id", "type": "string"}],
                }
            ],
        }
        resp = await admin_client.post("/inventory/templates", json=body)
        assert resp.status_code == 422, resp.text
        [item] = resp.json()["detail"]
        assert item["msg"] == "Value error, Field keys reserved for driver context: device_id"

        template = await _create_template(admin_client, driver["id"], f"int-tmpl-{suffix}")
        template_id = template["id"]
        sections = [
            {
                "name": "General",
                "fields": [
                    {"key": "model", "label": "Model", "type": "string"},
                    {"key": "USER_ID", "label": "User", "type": "string"},
                ],
            }
        ]
        resp = await admin_client.put(
            f"/inventory/templates/{template_id}", json={"sections": sections}
        )
        assert (resp.status_code, resp.json()) == (
            422,
            {"detail": "Field keys reserved for driver context: USER_ID"},
        )
    finally:
        if template_id:
            await _delete_template(admin_client, template_id)
        await _delete_driver(admin_client, driver["id"])


async def test_a_template_may_not_add_field_keys_that_differ_only_in_case(admin_client):
    """INV-TPL-32 (#1802) through the gateway: the inventory image refuses two field keys
    that differ only in case, across two sections on create and in one section on an
    update that adds one, naming the keys."""
    suffix = uuid.uuid4().hex[:8]
    driver = await _upload_driver(admin_client, name=f"int-driver-{suffix}")
    template_id = None

    def field(key: str) -> dict:
        return {"key": key, "label": key, "type": "string"}

    try:
        body = {
            "name": f"int-tmpl-{suffix}",
            "template_type": "device",
            "driver_id": driver["id"],
            "vendor": "IntegrationVendor",
            "model": "IntegrationModel",
            "sections": [
                {"name": "General", "fields": [field("ip")]},
                {"name": "More", "fields": [field("IP")]},
            ],
        }
        resp = await admin_client.post("/inventory/templates", json=body)
        assert resp.status_code == 422, resp.text
        [item] = resp.json()["detail"]
        assert item["msg"] == "Value error, Field keys that differ only in case: ip, IP"

        template = await _create_template(admin_client, driver["id"], f"int-tmpl-{suffix}")
        template_id = template["id"]
        sections = [{"name": "General", "fields": [field("model"), field("Model")]}]
        resp = await admin_client.put(
            f"/inventory/templates/{template_id}", json={"sections": sections}
        )
        assert (resp.status_code, resp.json()) == (
            422,
            {"detail": "Field keys that differ only in case: model, Model"},
        )
    finally:
        if template_id:
            await _delete_template(admin_client, template_id)
        await _delete_driver(admin_client, driver["id"])
