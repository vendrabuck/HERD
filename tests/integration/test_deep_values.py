"""Execution's depth bounds against a running stack (issues #1905, #1915).

- POST /execution/execute whose `method_kwargs` nests one level past 63 answers the one
  `json_too_deep` 422 item through the gateway, and no run row is written
  (CFG-EXEC-18).
- A driver whose `config_schema()` publishes a schema nested 300 levels is uploaded to
  inventory; inventory's schema proxy reads execution's internal config-schema route,
  which stored no schema for it, and answers the registry's Management schema with
  `source` `registry`, never a 500 (CFG-SCHEMA-14, CFG-SCHEMA-9).
"""

from __future__ import annotations

import io
import tarfile
import uuid
from typing import Any

import pytest

pytestmark = pytest.mark.asyncio

BOUND = 63


def _kwargs(levels: int) -> dict:
    """A `method_kwargs` object `levels` levels deep, itself level 1."""
    value: Any = "deep"
    for level in range(levels, 1, -1):
        value = [value] if level % 2 else {"k": value}
    return {"deep": value}


async def test_an_execute_with_arguments_past_the_bound_is_refused_and_writes_no_run(
    admin_client, fresh_device
):
    resp = await admin_client.post(
        "/execution/execute",
        json={
            "device_id": fresh_device["id"],
            "action": "configure",
            "user_id": str(uuid.uuid4()),
            "method_kwargs": _kwargs(BOUND + 1),
        },
    )
    assert (resp.status_code, resp.json()) == (
        422,
        {
            "detail": [
                {
                    "type": "json_too_deep",
                    "loc": ["body", "method_kwargs"],
                    "msg": "Value is nested deeper than 63 levels",
                }
            ]
        },
    )
    runs = await admin_client.get("/execution/runs", params={"device_id": fresh_device["id"]})
    assert runs.status_code == 200, runs.text
    assert runs.json()["total"] == 0, runs.json()


_DEEP_SCHEMA_DRIVER = """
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
        value = "deep"
        for level in range(300, 1, -1):
            value = [value] if level % 2 else {"k": value}
        return {"type": "object", "deep": value}
"""


def _tarball() -> bytes:
    data = _DEEP_SCHEMA_DRIVER.encode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo("driver.py")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


async def test_a_driver_publishing_a_schema_past_the_bound_is_answered_the_registry(
    admin_client,
):
    upload = await admin_client.post(
        "/inventory/drivers",
        files={"file": ("deep_schema.tar.gz", _tarball(), "application/gzip")},
        data={
            "name": f"int-deep-schema-{uuid.uuid4().hex[:8]}",
            "connection_type": "Management",
            "description": "integration: a config schema nested past the bound",
        },
    )
    assert upload.status_code == 201, upload.text
    driver = upload.json()
    try:
        resp = await admin_client.get(f"/inventory/drivers/{driver['id']}/config-schema")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert (body["driver_id"], body["connection_type"], body["source"]) == (
            driver["id"],
            "Management",
            "registry",
        )
        assert set(body["schema"]["properties"]) == {"vlan", "ip", "hostname", "description"}
    finally:
        await admin_client.delete(f"/inventory/drivers/{driver['id']}")
