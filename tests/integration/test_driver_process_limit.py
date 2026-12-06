"""Live coverage for issue #1747: a driver that forks without bound stops at the
execution container's process limit, the service keeps answering, and once the call
ends the container has every slot back.

RLIMIT_NPROC, which the sandbox used to set to 1024 on every driver child, counts every
process and thread of the uid across the whole host, so load elsewhere failed drivers.
It is now off by default, and the bound is the execution container's cgroup process
limit (compose `pids_limit: ${EXECUTION_PIDS_LIMIT:-1024}`, CFG-SBX-4), which only a
running container can show. The limit and the container's init are read from Docker
(`docker inspect` of the stack's execution container, bare `docker compose`, so
COMPOSE_FILE and COMPOSE_PROJECT_NAME from the environment pick the stack, as for every
other compose call the tests make), never from this process's environment.

Uploads a Management driver whose `status` starts `sleep` processes one after another
and keeps them, at most the limit + 64 of them: a hard cap above the limit, so that if
the limit were not in force the driver would stop by itself, return, and its process
group (every `sleep` included) would be killed when the call ends, never leaving more
than the cap on the host. With the limit in force a start is refused before the cap;
the driver lets that error end the call, and the run must be FAILED with the fixed
text of CFG-SBX-10. While the call runs, `/execution/health` is read every 0.2 s and
must answer 200 each time.

Then recovery, which is what the container's init is for (CFG-SBX-5): the killed
`sleep` processes were handed to the container's PID 1, and they leave the count only
once it reaps them. Inside the container no process may stay defunct (read through
`docker compose exec`, with `pids.current` in the message), and the driver's `login`,
which starts 100 `sleep` processes and ends them, must succeed. Without an init every
killed `sleep` stays defunct and holds its slot, the container stays at its limit, and
that `login` is refused.

Self-seeds its own driver, template, and device, and tears them down in the teardown
contract's order (docs/specs/TESTING.md): the device through `delete_device_checked`,
then the template, then the driver.
"""

import asyncio
import io
import json
import subprocess
import tarfile
import time
import uuid

import pytest
from conftest import REPO_ROOT

from ._device_teardown import delete_device_checked

pytestmark = pytest.mark.asyncio

LIMIT_REFUSED_ERROR = (
    "driver could not start a thread or process: a limit refused it "
    "(EXECUTION_PIDS_LIMIT, DRIVER_RLIMIT_NPROC, DRIVER_RLIMIT_AS_BYTES)"
)

# How many processes the recovery call starts at once.
RECOVERY_STARTS = 100

# Run inside the execution container: its defunct processes and its cgroup's count.
_COUNT_TASKS = """
import json, os
defunct = 0
for entry in os.listdir("/proc"):
    if entry.isdigit():
        try:
            with open(f"/proc/{entry}/stat") as f:
                if f.read().rsplit(")", 1)[1].split()[0] == "Z":
                    defunct += 1
        except OSError:
            pass
current = None
for path in ("/sys/fs/cgroup/pids.current", "/sys/fs/cgroup/pids/pids.current"):
    try:
        with open(path) as f:
            current = int(f.read())
        break
    except (OSError, ValueError):
        pass
print(json.dumps({"defunct": defunct, "current": current}))
"""


def _forking_driver(start_cap: int) -> str:
    return f"""
import subprocess


class Driver:
    def __init__(self, context):
        self.context = context

    def login(self):
        children = [subprocess.Popen(["sleep", "60"]) for _ in range({RECOVERY_STARTS})]
        for child in children:
            child.kill()
            child.wait()
        return {{"success": True, "started": len(children)}}

    def logout(self):
        return {{"success": True}}

    def configure(self, **kwargs):
        return {{"success": True}}

    def backup(self):
        return {{"success": True, "config": ""}}

    def status(self):
        children = []
        for _ in range({start_cap}):
            children.append(subprocess.Popen(["sleep", "120"]))
        return {{"started": len(children)}}
"""


def _docker(*args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(list(args), cwd=REPO_ROOT, capture_output=True, text=True, timeout=60)
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired) as exc:
        pytest.fail(f"cannot read the execution container through docker: {exc}")


def _limit_and_init() -> tuple[int, bool]:
    """The execution container's process limit and whether it runs Docker's init."""
    cid = _docker("docker", "compose", "ps", "-q", "execution").stdout.strip()
    state = _docker(
        "docker", "inspect", "-f", "{{.HostConfig.PidsLimit}} {{.HostConfig.Init}}", cid
    )
    assert cid and state.returncode == 0, (cid, state.stderr)
    limit, init = state.stdout.split()
    return int(limit), init == "true"


def _container_tasks() -> dict:
    probe = _docker("docker", "compose", "exec", "-T", "execution", "python", "-c", _COUNT_TASKS)
    assert probe.returncode == 0, probe.stderr
    return json.loads(probe.stdout)


def _wait_for_no_defunct(seconds: float = 15.0) -> dict:
    deadline = time.monotonic() + seconds
    while True:
        tasks = _container_tasks()
        if tasks["defunct"] == 0 or time.monotonic() > deadline:
            return tasks
        time.sleep(0.5)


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
    limit, init = _limit_and_init()
    assert init, "the execution container runs without `init: true`"
    assert limit > 0, f"the execution container has no process limit ({limit})"
    suffix = uuid.uuid4().hex[:8]
    driver_py = _forking_driver(limit + 64)
    files = {"file": ("forking.tar.gz", _tarball(driver_py), "application/gzip")}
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

        tasks = _wait_for_no_defunct()
        assert tasks["defunct"] == 0, f"processes left defunct after the call: {tasks}"

        after = await _execute(admin_client, device_id, "login")
        assert (after["status"], after["error"]) == ("SUCCESS", None), (after, tasks)
        assert json.loads(after["output"]) == {"success": True, "started": RECOVERY_STARTS}
        tasks = _wait_for_no_defunct()
        assert tasks["defunct"] == 0, f"processes left defunct after the recovery: {tasks}"
    finally:
        try:
            if device_id:
                await delete_device_checked(admin_client, device_id)
        finally:
            if template_id:
                await admin_client.delete(f"/inventory/templates/{template_id}")
            await admin_client.delete(f"/inventory/drivers/{driver['id']}")
