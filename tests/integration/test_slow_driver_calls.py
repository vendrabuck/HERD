"""Slow driver calls leave execution's database connections to its other requests (issue
#2386, CFG-EXEC-24), through the gateway, inventory, and execution.

More `status` calls than execution's pool has connections (5 and 10 more by default) go out
at once to a device whose driver takes CALL_SECONDS to answer. A run list request made while
they are out answers in a fraction of that time, and every run ends with the driver's own
answer. A call holds a worker thread, of which execution has the host's CPU count plus 4, at
most 32: on a host with fewer than 12 the pool is not used up either way, and what is
checked is that the calls and the list work side by side.
"""

import asyncio
import io
import tarfile
import time
import uuid

import pytest

from tests.integration._device_teardown import delete_device_checked

CALLS = 20
CALL_SECONDS = 8

SLOW_DRIVER = f"""import time


class Driver:
    def __init__(self, context):
        self.context = context

    def login(self):
        return {{"success": True}}

    def logout(self):
        return {{"success": True}}

    def status(self):
        time.sleep({CALL_SECONDS})
        return {{"reachable": True, "answered_after": {CALL_SECONDS}}}

    def backup(self):
        return {{"success": True}}

    def configure(self, **config):
        return {{"success": True}}
""".encode()


def _tarball() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo("driver.py")
        info.size = len(SLOW_DRIVER)
        tf.addfile(info, io.BytesIO(SLOW_DRIVER))
    return buf.getvalue()


@pytest.mark.timeout(150)
async def test_a_run_list_answers_while_more_calls_are_out_than_the_pool_holds(admin_client):
    suffix = uuid.uuid4().hex[:8]
    driver_id = template_id = device_id = None
    calls: list[asyncio.Task] = []
    try:
        driver = await admin_client.post(
            "/inventory/drivers",
            files={"file": ("slow.tar.gz", _tarball(), "application/gzip")},
            data={"name": f"int-slow-status-{suffix}", "connection_type": "Management"},
        )
        assert driver.status_code == 201, driver.text
        driver_id = driver.json()["id"]
        template = await admin_client.post(
            "/inventory/templates",
            json={
                "name": f"int-slow-status-tpl-{suffix}",
                "template_type": "device",
                "driver_id": driver_id,
                "vendor": "Integration",
                "model": "Slow",
                "sections": [
                    {
                        "name": "General",
                        "fields": [{"key": "model", "label": "Model", "type": "string"}],
                    }
                ],
            },
        )
        assert template.status_code == 201, template.text
        template_id = template.json()["id"]
        device = await admin_client.post(
            "/inventory/devices",
            json={
                "name": f"int-slow-status-dev-{suffix}",
                "template_id": template_id,
                "topology_type": "PHYSICAL",
                "status": "AVAILABLE",
                "field_data": {"model": "test"},
            },
        )
        assert device.status_code == 201, device.text
        device_id = device.json()["id"]
        body = {"device_id": device_id, "action": "login", "user_id": str(uuid.uuid4())}
        first = await admin_client.post("/execution/execute", json=body)  # fills the cache
        assert first.json()["status"] == "SUCCESS", first.text

        async def status_of_the_device():
            return await admin_client.post(
                "/execution/execute", json={**body, "action": "status"}, timeout=120
            )

        calls = [asyncio.create_task(status_of_the_device()) for _ in range(CALLS)]
        listing = {"device_id": device_id, "status": "RUNNING"}
        slowest, seen_running, lists = 0.0, 0, 0
        deadline = time.monotonic() + CALL_SECONDS - 2
        while time.monotonic() < deadline:
            asked = time.monotonic()
            runs = await admin_client.get("/execution/runs", params=listing)
            slowest = max(slowest, time.monotonic() - asked)
            assert runs.status_code == 200, runs.text
            seen_running, lists = max(seen_running, runs.json()["total"]), lists + 1
            await asyncio.sleep(0.2)
        assert seen_running > 0 and lists > 5
        assert slowest < CALL_SECONDS / 2

        for answer in await asyncio.gather(*calls):
            assert answer.status_code == 201, answer.text
            assert answer.json()["status"] == "SUCCESS", answer.text
        runs = await admin_client.get(
            "/execution/runs", params={"device_id": device_id, "status": "SUCCESS", "limit": 100}
        )
        assert runs.json()["total"] == CALLS + 1
    finally:
        if calls:
            await asyncio.wait(calls)
        if device_id is not None:
            await delete_device_checked(admin_client, device_id)
        if template_id is not None:
            await admin_client.delete(f"/inventory/templates/{template_id}")
        if driver_id is not None:
            await admin_client.delete(f"/inventory/drivers/{driver_id}")
