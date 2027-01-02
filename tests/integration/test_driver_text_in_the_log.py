"""Live coverage for CFG-SBX-13: execution's container log names the class and the length
of a driver's text, and holds none of it.

Uploads a Management driver whose methods each put a marker in one place: an answer the
service cannot read (`status`), stderr before an exit status of its own (`login`), and the
message of an exception (`backup`). Runs each through `/api/execution/execute`, checks what
the run stores, and then reads `docker compose logs` of execution for the time of the test:
the marker, made for this test, is in no line, and a line names each run with the length.

It drives `docker compose` from the repo root (bare, so COMPOSE_FILE and
COMPOSE_PROJECT_NAME from the environment pick the stack) and skips when docker compose
cannot read the container's log.

Self-seeds its own driver, template, and device, and tears them down in the teardown
contract's order (docs/specs/TESTING.md).
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from ._device_teardown import delete_device_checked
from .test_consumer_start_retry_live import _compose
from .test_driver_answer_channel import _execute, _tarball

pytestmark = pytest.mark.asyncio

MARKER = f"MARKER-VALUE-{uuid.uuid4().hex}"

DRIVER = f"""
import sys


class Driver:
    def __init__(self, context):
        pass

    def login(self):
        print("{MARKER}", file=sys.stderr)
        sys.exit(3)

    def status(self):
        sys.set_int_max_str_digits(0)
        return {{"note": "{MARKER}", "n": 10**5000}}

    def backup(self):
        raise ValueError("{MARKER}")

    def logout(self):
        return {{"success": True}}

    def configure(self, **kwargs):
        return {{"success": True}}
"""

# What the run of each method stores, and what the line that names the run says.
RUNS = {
    "login": (
        "driver process exited with status 3",
        f"it wrote {len(MARKER) + 1} characters",
    ),
    "status": (
        "driver process exited 0 with an answer that is not JSON",
        "driver process exited 0 with an answer that is not JSON",
    ),
    "backup": ("driver raised ValueError", f"its message has {len(MARKER)} characters"),
}


async def _execution_log(since: datetime) -> list[str]:
    logs = await _compose("logs", "--no-color", "--since", since.isoformat(), "execution")
    if logs is None or logs.returncode != 0:
        pytest.skip("docker compose cannot read execution's log from the test host")
    return (logs.stdout + logs.stderr).splitlines()


async def test_the_execution_log_tells_a_drivers_text_by_class_and_length(admin_client):
    suffix = uuid.uuid4().hex[:8]
    # The container's clock is the host's; the margin only covers the log's own rounding.
    since = datetime.now(timezone.utc) - timedelta(seconds=2)
    await _execution_log(since)
    files = {"file": ("telling.tar.gz", _tarball(DRIVER), "application/gzip")}
    data = {
        "name": f"int-telling-driver-{suffix}",
        "connection_type": "Management",
        "description": "integration driver whose text stays out of the log (CFG-SBX-13)",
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
                "name": f"int-telling-tmpl-{suffix}",
                "template_type": "device",
                "driver_id": driver["id"],
                "vendor": "IntegrationVendor",
                "model": "TellingModel",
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
                "name": f"int-telling-dev-{suffix}",
                "template_id": template_id,
                "topology_type": "PHYSICAL",
                "status": "AVAILABLE",
                "field_data": {"model": "telling"},
            },
        )
        resp.raise_for_status()
        device_id = resp.json()["id"]

        runs = {action: await _execute(admin_client, device_id, action) for action in RUNS}
        log = await _execution_log(since)
    finally:
        try:
            if device_id:
                await delete_device_checked(admin_client, device_id)
        finally:
            if template_id:
                await admin_client.delete(f"/inventory/templates/{template_id}")
            await admin_client.delete(f"/inventory/drivers/{driver['id']}")

    assert [line for line in log if MARKER in line] == []
    for action, (error, told) in RUNS.items():
        run = runs[action]
        assert (run["status"], run["error"], run["output"]) == ("FAILED", error, None)
        lines = [line for line in log if run["id"] in line and told in line]
        assert lines and device_id in lines[0], (action, told)
    answer = len(f'{{"note": "{MARKER}", "n": }}') + 5001 + 1
    read = f"an answer that is not JSON (ValueError, {answer} characters), from status"
    assert [line for line in log if read in line and device_id in line]
