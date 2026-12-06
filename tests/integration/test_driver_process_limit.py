"""Live coverage for issue #1747: a driver that forks without bound stops at the
execution container's process limit, and the service keeps answering.

RLIMIT_NPROC, which the sandbox used to set to 1024 on every driver child, counts every
process and thread of the uid across the whole host, so load elsewhere failed drivers.
It is now off by default, and the bound is the execution container's cgroup process
limit (compose `pids_limit: ${EXECUTION_PIDS_LIMIT:-1024}`, CFG-SBX-4), which only a
running container can show.

Uploads a Management driver whose `status` starts `sleep` processes one after another
and keeps them, at most `EXECUTION_PIDS_LIMIT` + 64 of them: a hard cap above the limit,
so that if the limit were not in force the driver would stop by itself, return, and its
process group (every `sleep` included) would be killed when the call ends, never
leaving more than the cap on the host. With the limit in force a start is refused before
the cap; the driver lets that error end the call, and the run must be FAILED with the
fixed text of CFG-SBX-10. While the call runs, `/execution/health` is read every 0.2 s
and must answer 200 each time; after it, a `login` on the same device must succeed,
since the group kill gave the container its processes back.

Self-seeds its own driver, template, and device, and tears them down in the teardown
contract's order (docs/specs/TESTING.md): the device through `delete_device_checked`,
then the template, then the driver. The limit the stack runs with is read from this
process's `EXECUTION_PIDS_LIMIT` (unset means the compose default, 1024); a stack
started with another value must be tested with the same value in the environment.
"""

import asyncio
import io
import os
import tarfile
import uuid

import pytest

from ._device_teardown import delete_device_checked

pytestmark = pytest.mark.asyncio

LIMIT_REFUSED_ERROR = (
    "driver could not start a thread or process: a limit refused it "
    "(EXECUTION_PIDS_LIMIT, DRIVER_RLIMIT_NPROC, DRIVER_RLIMIT_AS_BYTES)"
)

# The container's limit as the stack under test was started with it.
PIDS_LIMIT = int(os.environ.get("EXECUTION_PIDS_LIMIT") or "1024")

# The most `sleep` processes the driver ever starts.
START_CAP = PIDS_LIMIT + 64

FORKING_DRIVER = f"""
import subprocess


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
        children = []
        for _ in range({START_CAP}):
            children.append(subprocess.Popen(["sleep", "120"]))
        return {{"started": len(children)}}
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
        timeout=90.0,
    )
    resp.raise_for_status()
    return resp.json()


@pytest.mark.timeout(240)
async def test_a_driver_that_forks_without_bound_stops_at_the_container_limit(admin_client):
    suffix = uuid.uuid4().hex[:8]
    files = {"file": ("forking.tar.gz", _tarball(FORKING_DRIVER), "application/gzip")}
    data = {
        "name": f"int-forking-driver-{suffix}",
        "connection_type": "Management",
        "description": "integration driver that forks up to a cap (issue #1747)",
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
                "name": f"int-forking-tmpl-{suffix}",
                "template_type": "device",
                "driver_id": driver["id"],
                "vendor": "IntegrationVendor",
                "model": "ForkingModel",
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
                "name": f"int-forking-dev-{suffix}",
                "template_id": template_id,
                "topology_type": "PHYSICAL",
                "status": "AVAILABLE",
                "field_data": {"model": "forking"},
            },
        )
        resp.raise_for_status()
        device_id = resp.json()["id"]

        run_task = asyncio.create_task(_execute(admin_client, device_id, "status"))
        health_codes = []
        while not run_task.done():
            health = await admin_client.get("/execution/health")
            health_codes.append(health.status_code)
            await asyncio.sleep(0.2)
        run = await run_task

        assert health_codes, "the call ended before one health read"
        assert set(health_codes) == {200}, health_codes
        assert (run["status"], run["error"], run["output"]) == (
            "FAILED",
            LIMIT_REFUSED_ERROR,
            None,
        ), run
        fetched = await admin_client.get(f"/execution/runs/{run['id']}")
        fetched.raise_for_status()
        assert fetched.json()["error"] == LIMIT_REFUSED_ERROR

        after = await _execute(admin_client, device_id, "login")
        assert (after["status"], after["error"]) == ("SUCCESS", None), after
    finally:
        try:
            if device_id:
                await delete_device_checked(admin_client, device_id)
        finally:
            if template_id:
                await admin_client.delete(f"/inventory/templates/{template_id}")
            await admin_client.delete(f"/inventory/drivers/{driver['id']}")
