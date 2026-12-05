"""Live coverage for issue #1701: a driver that writes to stdout keeps its answer.

The sandbox child used to send the driver method's answer on the same stdout the
driver, its libraries, and its child processes write to, so one `print` made the
answer unparsable and the run stored `{"raw_output": ...}` as a success. The runner
now points stdout at stderr before any driver code loads and writes the answer on a
descriptor of its own.

Uploads a Management driver package whose every method writes to stdout (at import,
in `__init__`, in the method, through descriptor 1, and from a child process) and to
stderr, then runs two actions through `/api/execution/execute`: `login` returns
`{"success": false, ...}` and must run FAILED with the driver's own error, and `status`
returns bare data and must run SUCCESS with exactly that data as the stored output.

Self-seeds its own driver, template, and device, and tears them down in the
teardown contract's order (docs/specs/TESTING.md): the device through
`delete_device_checked`, then the template, then the driver.
"""

import io
import json
import tarfile
import uuid

import pytest

from ._device_teardown import delete_device_checked

pytestmark = pytest.mark.asyncio

LOGIN_ANSWER = {"success": False, "error": "printing driver refused the login"}
STATUS_ANSWER = {"reachable": True, "version": "9.1", "ports": ["eth1", "eth2"]}

PRINTING_DRIVER = f"""
import os, subprocess, sys

print("STRAY-import")


class Driver:
    def __init__(self, context):
        self.context = context
        print("STRAY-init")

    def _chatter(self):
        print("STRAY-method")
        os.write(1, b"STRAY-fd-1\\n")
        subprocess.run([sys.executable, "-c", "print('STRAY-child')"], check=True)
        sys.stderr.write("STRAY-stderr\\n")

    def login(self):
        self._chatter()
        return {LOGIN_ANSWER!r}

    def logout(self):
        self._chatter()
        return {{"success": True}}

    def configure(self, **kwargs):
        self._chatter()
        return {{"success": True}}

    def backup(self):
        self._chatter()
        return {{"success": True, "config": ""}}

    def status(self):
        self._chatter()
        return {STATUS_ANSWER!r}
"""


def _tarball(driver_py: str) -> bytes:
    data = driver_py.encode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo("driver.py")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


async def _execute(client, device_id: str, action: str) -> dict:
    resp = await client.post(
        "/execution/execute",
        json={"device_id": device_id, "action": action, "user_id": str(uuid.uuid4())},
    )
    resp.raise_for_status()
    return resp.json()


async def test_a_driver_that_writes_to_stdout_keeps_its_answer(admin_client):
    """login's {"success": false} runs FAILED with the driver's error; status's
    bare data runs SUCCESS with that data, exactly, as the stored output; no
    stray text is in either run."""
    suffix = uuid.uuid4().hex[:8]
    files = {"file": ("printing.tar.gz", _tarball(PRINTING_DRIVER), "application/gzip")}
    data = {
        "name": f"int-printing-driver-{suffix}",
        "connection_type": "Management",
        "description": "integration driver that writes to stdout (issue #1701)",
    }
    resp = await admin_client.post("/inventory/drivers", files=files, data=data)
    resp.raise_for_status()
    driver = resp.json()
    template_id = None
    device_id = None
    try:
        resp = await admin_client.post(
            "/inventory/templates",
            json={
                "name": f"int-printing-tmpl-{suffix}",
                "template_type": "device",
                "driver_id": driver["id"],
                "vendor": "IntegrationVendor",
                "model": "PrintingModel",
                "sections": [
                    {
                        "name": "General",
                        "fields": [{"key": "model", "label": "Model", "type": "string"}],
                    }
                ],
            },
        )
        resp.raise_for_status()
        template_id = resp.json()["id"]
        resp = await admin_client.post(
            "/inventory/devices",
            json={
                "name": f"int-printing-dev-{suffix}",
                "template_id": template_id,
                "topology_type": "PHYSICAL",
                "status": "AVAILABLE",
                "field_data": {"model": "printing"},
            },
        )
        resp.raise_for_status()
        device_id = resp.json()["id"]

        login = await _execute(admin_client, device_id, "login")
        assert (login["status"], login["error"]) == ("FAILED", LOGIN_ANSWER["error"])
        assert json.loads(login["output"]) == LOGIN_ANSWER

        status = await _execute(admin_client, device_id, "status")
        assert (status["status"], status["error"]) == ("SUCCESS", None)
        assert json.loads(status["output"]) == STATUS_ANSWER

        for run in (login, status):
            assert "STRAY" not in json.dumps(run)
            fetched = await admin_client.get(f"/execution/runs/{run['id']}")
            fetched.raise_for_status()
            assert fetched.json()["output"] == run["output"]
            assert fetched.json()["status"] == run["status"]
    finally:
        try:
            if device_id:
                await delete_device_checked(admin_client, device_id)
        finally:
            if template_id:
                await admin_client.delete(f"/inventory/templates/{template_id}")
            await admin_client.delete(f"/inventory/drivers/{driver['id']}")
