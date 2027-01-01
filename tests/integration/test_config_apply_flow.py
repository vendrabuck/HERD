"""Config versions, a scheduled dry run, and its confirmation against a running stack
(issues #1100 and #1104).

The device runs the checked-in `drivers/frr_mgmt` package. In a dry run that driver
records every command as `simulated` and opens no SSH session (its module docstring
and `configure`), so the whole flow needs no router: inventory validates the version
against the driver's published schema (execution loads the package to read it), the
apply scheduler fires the job through execution's `POST /execute/internal`, the run
records the transcript, and the confirm writes a real job that the test cancels before
it is due.

The scheduler fires a job only while its creator still has authority on the device
(CFG-SCHED-6), and an admin has no standing of its own there, so the admin books an
ACTIVE reservation of the device first and names it on the job; that is also the
reservation_id check of CFG-JOB-4 passing against the real reservations service.

`docker-compose.override.yml` runs the dev and gate stacks' scheduler every 2 seconds
(production default 30) so the job fires inside the suite's 30 second cap.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import tarfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from ._device_teardown import delete_device_checked

pytestmark = pytest.mark.asyncio

FRR_MGMT_DIR = Path(__file__).resolve().parents[2] / "drivers" / "frr_mgmt"
COMMANDS = ["ip route 192.0.2.0/24 blackhole", "ip route 198.51.100.0/24 blackhole"]
TERMINAL = {"success", "failed", "skipped", "cancelled"}
ADMIN_MISMATCH_DETAIL = (
    "reservation_id must reference an active reservation that includes this device"
)


def _frr_mgmt_tarball() -> bytes:
    """Package the checked-in drivers/frr_mgmt directory for upload, unchanged."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name in ("driver.py", "driver_metadata.json"):
            tf.add(FRR_MGMT_DIR / name, arcname=name)
    return buf.getvalue()


@pytest.fixture(scope="session")
async def frr_mgmt_template(base_url, admin_token):
    """The frr_mgmt driver and a device template on it, once per session."""
    async with httpx.AsyncClient(
        base_url=base_url,
        verify=False,
        timeout=30.0,
        headers={"Authorization": f"Bearer {admin_token}"},
    ) as client:
        metadata = json.loads((FRR_MGMT_DIR / "driver_metadata.json").read_text())
        assert metadata["supports_dry_run"] is True
        drv = await client.post(
            "/inventory/drivers",
            files={"file": ("frr_mgmt.tar.gz", _frr_mgmt_tarball(), "application/gzip")},
            data={
                "name": f"int-frr-mgmt-{uuid.uuid4().hex[:8]}",
                "connection_type": "Management",
                "description": "integration: frr_mgmt for scheduled dry runs",
            },
        )
        drv.raise_for_status()
        driver = drv.json()
        assert driver["supports_dry_run"] is True
        tpl = await client.post(
            "/inventory/templates",
            json={
                "name": f"int-frr-mgmt-tpl-{uuid.uuid4().hex[:8]}",
                "template_type": "device",
                "driver_id": driver["id"],
                "vendor": "FRRouting",
                "model": "IntegrationRouter",
                "sections": [
                    {
                        "name": "General",
                        "fields": [{"key": "model", "label": "Model", "type": "string"}],
                    }
                ],
            },
        )
        tpl.raise_for_status()
        template = tpl.json()
        yield template
        await client.delete(f"/inventory/templates/{template['id']}")
        await client.delete(f"/inventory/drivers/{driver['id']}")


@pytest.fixture
async def frr_device(admin_client, frr_mgmt_template):
    resp = await admin_client.post(
        "/inventory/devices",
        json={
            "name": f"int-frr-dev-{uuid.uuid4().hex[:8]}",
            "template_id": frr_mgmt_template["id"],
            "topology_type": "PHYSICAL",
            "status": "AVAILABLE",
            "field_data": {"model": "test"},
        },
    )
    resp.raise_for_status()
    device = resp.json()
    try:
        yield device
    finally:
        # Deleting the device also removes its versions and apply jobs (CFG-VER-15).
        await delete_device_checked(admin_client, device["id"])


async def _book(admin_client, device_id: str) -> dict:
    now = datetime.now(timezone.utc)
    resp = await admin_client.post(
        "/reservations/",
        json={
            "device_ids": [device_id],
            "purpose": f"config apply flow {uuid.uuid4().hex[:6]}",
            "start_time": now.isoformat(),
            "end_time": (now + timedelta(hours=1)).isoformat(),
        },
    )
    assert resp.status_code == 201, resp.text
    reservation = resp.json()
    assert reservation["status"] == "ACTIVE", reservation
    return reservation


async def _wait_for_terminal(admin_client, job_id: str, budget_seconds: float) -> dict:
    deadline = time.monotonic() + budget_seconds
    while True:
        resp = await admin_client.get(f"/inventory/apply-jobs/{job_id}")
        assert resp.status_code == 200, resp.text
        job = resp.json()
        if job["status"] in TERMINAL or time.monotonic() >= deadline:
            return job
        await asyncio.sleep(0.5)


async def test_scheduled_dry_run_fires_and_its_confirm_queues_a_real_apply(
    admin_client, frr_device
):
    device_id = frr_device["id"]
    reservation = await _book(admin_client, device_id)
    promoted_id: str | None = None
    try:
        version = await admin_client.post(
            f"/inventory/devices/{device_id}/config-versions",
            json={"config": {"commands": COMMANDS}, "description": "int dry run"},
        )
        assert version.status_code == 201, version.text
        version_id = version.json()["id"]

        scheduled = await admin_client.post(
            f"/inventory/devices/{device_id}/config-versions/{version_id}/schedule",
            json={
                "scheduled_for": (datetime.now(timezone.utc) + timedelta(seconds=2)).isoformat(),
                "dry_run": True,
                "reservation_id": reservation["id"],
            },
        )
        assert scheduled.status_code == 201, scheduled.text
        job = scheduled.json()
        assert job["status"] == "pending"
        assert job["dry_run"] is True
        assert job["reservation_id"] == reservation["id"]

        fired = await _wait_for_terminal(admin_client, job["id"], budget_seconds=18)
        assert fired["status"] == "success", fired
        assert fired["error"] is None
        run_id = fired["run_id"]
        assert run_id

        run = await admin_client.get(f"/execution/runs/{run_id}")
        assert run.status_code == 200, run.text
        run_body = run.json()
        assert run_body["status"] == "SUCCESS", run_body
        assert run_body["action"] == "configure"
        assert run_body["reservation_id"] == reservation["id"]
        assert run_body["input_params"]["dry_run"] is True
        assert run_body["input_params"]["config_version_id"] == version_id

        commands = await admin_client.get(f"/execution/runs/{run_id}/commands")
        assert commands.status_code == 200, commands.text
        transcript = commands.json()
        assert [row["command"] for row in transcript] == COMMANDS
        assert {row["exit_status"] for row in transcript} == {"simulated"}

        confirmed = await admin_client.post(f"/inventory/apply-jobs/{job['id']}/confirm")
        assert confirmed.status_code == 201, confirmed.text
        promoted = confirmed.json()
        promoted_id = promoted["id"]
        assert promoted_id != job["id"]
        assert promoted["status"] == "pending"
        assert promoted["dry_run"] is False
        assert promoted["version_id"] == version_id
        assert promoted["reservation_id"] == reservation["id"]

        # The promoted job is due 10 seconds out; cancel it so nothing is pushed
        # to a router that does not exist. A 204 means it never fires (CFG-STATE-4).
        cancelled = await admin_client.delete(f"/inventory/apply-jobs/{promoted_id}")
        assert cancelled.status_code == 204, cancelled.text
        promoted_id = None

        source = await admin_client.get(f"/inventory/apply-jobs/{job['id']}")
        assert source.json()["status"] == "success"
        assert source.json()["dry_run"] is True
    finally:
        if promoted_id is not None:
            await admin_client.delete(f"/inventory/apply-jobs/{promoted_id}")
        await admin_client.delete(f"/reservations/{reservation['id']}")


@pytest.mark.parametrize("grant", ["kept", "deleted"])
async def test_a_scheduled_apply_follows_its_creators_grant_at_the_due_time(
    admin_client, user_client, frr_device, grant
):
    """CFG-SCHED-6 and IAM-ACL-12 (issue #2254) against the real acl and auth services: a
    user with no reservation schedules a dry run on a `manage` grant to their group. With
    the grant still there at the due time the job fires; with it deleted meanwhile the
    job is skipped at once with the reason that they are no longer authorized, not kept as
    a question nobody answered."""
    device_id = frr_device["id"]
    me = await user_client.get("/auth/me")
    assert me.status_code == 200, me.text
    group = await admin_client.post(
        "/auth/groups",
        json={"name": f"int-apply-group-{uuid.uuid4().hex[:8]}", "description": "integration"},
    )
    assert group.status_code == 201, group.text
    group_id = group.json()["id"]
    grant_id: str | None = None
    try:
        added = await admin_client.post(
            f"/auth/groups/{group_id}/members/bulk", json={"user_ids": [me.json()["id"]]}
        )
        assert added.status_code == 200, added.text
        granted = await admin_client.post(
            "/acl/grants",
            json={
                "group_id": group_id,
                "resource_type": "device",
                "resource_id": device_id,
                "permission": "manage",
            },
        )
        assert granted.status_code == 201, granted.text
        grant_id = granted.json()["id"]
        version = await admin_client.post(
            f"/inventory/devices/{device_id}/config-versions",
            json={"config": {"commands": COMMANDS}, "description": "int grant"},
        )
        assert version.status_code == 201, version.text
        scheduled = await user_client.post(
            f"/inventory/devices/{device_id}/config-versions/{version.json()['id']}/schedule",
            json={
                "scheduled_for": (datetime.now(timezone.utc) + timedelta(seconds=4)).isoformat(),
                "dry_run": True,
            },
        )
        assert scheduled.status_code == 201, scheduled.text
        if grant == "deleted":
            gone = await admin_client.delete(f"/acl/grants/{grant_id}")
            assert gone.status_code == 204, gone.text
            grant_id = None

        # Read as the admin: the user is in none of the device's groups (CFG-AUTH-5).
        job = await _wait_for_terminal(admin_client, scheduled.json()["id"], budget_seconds=18)
        expected = {
            "kept": ("success", None),
            "deleted": ("skipped", "creator no longer authorized for this device"),
        }[grant]
        assert (job["status"], job["error"]) == expected, job
        assert job["fired_at"] is not None
    finally:
        if grant_id is not None:
            await admin_client.delete(f"/acl/grants/{grant_id}")
        await admin_client.delete(f"/auth/groups/{group_id}")


@contextlib.asynccontextmanager
async def _account_with_standing(admin_client, base_url, device_id: str, standing: str):
    """An account made for the test, its own client, and its standing on the device: a
    `manage` grant to its group, or an ACTIVE reservation it books itself, for which its
    group is given sight of the device. Yields the client and the account's id."""
    email = f"int-apply-{uuid.uuid4().hex[:10]}@example.com"
    password = f"Pw-{uuid.uuid4().hex}"
    registered = await admin_client.post(
        "/auth/register",
        json={"email": email, "password": password, "username": email.split("@")[0]},
    )
    assert registered.status_code == 201, registered.text
    user_id = registered.json()["id"]
    undo: list[str] = []

    async def make(path: str, body: dict, resource: str) -> str:
        resp = await admin_client.post(path, json=body)
        assert resp.status_code == 201, resp.text
        undo.append(f"{resource}/{resp.json()['id']}")
        return resp.json()["id"]

    async def bulk(path: str, body: dict) -> None:
        resp = await admin_client.post(path, json=body)
        assert resp.status_code == 200, resp.text

    try:
        name = {"name": f"int-apply-{uuid.uuid4().hex[:8]}", "description": "integration"}
        group_id = await make("/auth/groups", name, "/auth/groups")
        await bulk(f"/auth/groups/{group_id}/members/bulk", {"user_ids": [user_id]})
        if standing == "grant":
            grant = {
                "group_id": group_id,
                "resource_type": "device",
                "resource_id": device_id,
                "permission": "manage",
            }
            await make("/acl/grants", grant, "/acl/grants")
        else:
            pool = "/inventory/device-groups"
            pool_id = await make(pool, name, pool)
            await bulk(f"{pool}/{pool_id}/devices/bulk", {"device_ids": [device_id]})
            await bulk(f"{pool}/{pool_id}/permissions/bulk", {"user_group_ids": [group_id]})
        async with httpx.AsyncClient(base_url=base_url, verify=False, timeout=30.0) as client:
            login = await client.post("/auth/login", json={"email": email, "password": password})
            assert login.status_code == 200, login.text
            client.headers["Authorization"] = f"Bearer {login.json()['access_token']}"
            if standing == "reservation":
                undo.append(f"/reservations/{(await _book(client, device_id))['id']}")
            yield client, user_id
    finally:
        for path in reversed(undo):
            await admin_client.delete(path)
        await admin_client.post(f"/auth/users/{user_id}/deactivate")


@pytest.mark.parametrize("account", ["active", "not active"])
@pytest.mark.parametrize("standing", ["grant", "reservation"])
async def test_a_scheduled_apply_fires_only_for_an_active_account(
    admin_client, base_url, frr_device, standing, account
):
    """CFG-AUTH-7 against the real auth, acl, and reservations services: at its due time a
    dry run fires when auth says its creator's account is active, and is skipped with the
    reason of a no when auth says it is not."""
    device_id = frr_device["id"]
    version = await admin_client.post(
        f"/inventory/devices/{device_id}/config-versions",
        json={"config": {"commands": COMMANDS}, "description": "int account"},
    )
    assert version.status_code == 201, version.text
    async with _account_with_standing(admin_client, base_url, device_id, standing) as made:
        client, user_id = made
        scheduled = await client.post(
            f"/inventory/devices/{device_id}/config-versions/{version.json()['id']}/schedule",
            json={
                "scheduled_for": (datetime.now(timezone.utc) + timedelta(seconds=4)).isoformat(),
                "dry_run": True,
            },
        )
        assert scheduled.status_code == 201, scheduled.text
        if account == "not active":
            changed = await admin_client.post(f"/auth/users/{user_id}/deactivate")
            assert changed.status_code == 200, changed.text
            assert changed.json()["is_active"] is False

        job = await _wait_for_terminal(admin_client, scheduled.json()["id"], budget_seconds=18)
        expected = {
            "active": ("success", None),
            "not active": ("skipped", "creator no longer authorized for this device"),
        }[account]
        assert (job["status"], job["error"]) == expected, job


async def test_schedule_refuses_a_reservation_that_does_not_hold_the_device(
    admin_client, fresh_devices
):
    """CFG-JOB-4 (issue #1104) against the real reservations service: an ACTIVE
    reservation of another device is refused on this one, and no job is written."""
    held, other = await fresh_devices(2)
    reservation = await _book(admin_client, held["id"])
    try:
        version = await admin_client.post(
            f"/inventory/devices/{other['id']}/config-versions",
            json={"config": {"hostname": "int-scope"}},
        )
        assert version.status_code == 201, version.text
        resp = await admin_client.post(
            f"/inventory/devices/{other['id']}/config-versions/{version.json()['id']}/schedule",
            json={
                "scheduled_for": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
                "reservation_id": reservation["id"],
            },
        )
        assert resp.status_code == 422, resp.text
        assert resp.json() == {"detail": ADMIN_MISMATCH_DETAIL}
        jobs = await admin_client.get(f"/inventory/devices/{other['id']}/apply-jobs")
        assert jobs.status_code == 200, jobs.text
        assert jobs.json()["total"] == 0
    finally:
        await admin_client.delete(f"/reservations/{reservation['id']}")


async def test_a_refused_frr_config_is_never_quoted_back_or_stored(admin_client, frr_device):
    """Issue #1457 against the running stack: a config version and a direct
    configure that break the frr_mgmt schema's line bound answer 422 naming the
    line's position and the bound; neither the 422s, the stored run, nor the run
    list holds the password the refused line carried."""
    canary = f"S3cr3t-Canary-{uuid.uuid4().hex[:8]}"
    config = {"commands": [f"neighbor 192.0.2.1 password {canary} " + "x" * 500]}
    expected = (
        f"device '{frr_device['name']}': config failed schema validation at commands[0]: "
        "must be at most 512 characters long"
    )

    version = await admin_client.post(
        f"/inventory/devices/{frr_device['id']}/config-versions", json={"config": config}
    )
    assert version.status_code == 422, version.text
    assert version.json() == {"detail": expected}

    run = await admin_client.post(
        "/execution/execute",
        json={
            "device_id": frr_device["id"],
            "action": "configure",
            "user_id": str(uuid.uuid4()),
            "method_kwargs": config,
        },
    )
    assert run.status_code == 422, run.text
    assert run.json() == {"detail": expected}

    runs = await admin_client.get("/execution/runs", params={"device_id": frr_device["id"]})
    assert runs.status_code == 200, runs.text
    items = runs.json()["items"]
    assert [(item["status"], item["error"]) for item in items] == [("FAILED", expected)]
    for text in (version.text, run.text, runs.text):
        assert canary not in text


# A Management driver whose configure takes ten seconds: long enough for a second request
# to be answered while the first is seen RUNNING, and inside execution's default bound.
SLOW_DRIVER = b"""import time


class Driver:
    def __init__(self, context):
        self.context = context

    def login(self):
        return {"success": True}

    def logout(self):
        return {"success": True}

    def status(self):
        return {"reachable": True}

    def backup(self):
        return {"success": True}

    def configure(self, **config):
        time.sleep(10)
        return {"success": True}
"""


def _slow_tarball() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo("driver.py")
        info.size = len(SLOW_DRIVER)
        tf.addfile(info, io.BytesIO(SLOW_DRIVER))
    return buf.getvalue()


@pytest.fixture
async def slow_device(admin_client):
    """The id of a device whose driver is `SLOW_DRIVER`, all of it gone afterwards."""
    suffix = uuid.uuid4().hex[:8]
    driver_id = template_id = device_id = None
    try:
        driver = await admin_client.post(
            "/inventory/drivers",
            files={"file": ("slow.tar.gz", _slow_tarball(), "application/gzip")},
            data={"name": f"int-slow-{suffix}", "connection_type": "Management"},
        )
        assert driver.status_code == 201, driver.text
        driver_id = driver.json()["id"]
        field = {"key": "model", "label": "Model", "type": "string"}
        template = await admin_client.post(
            "/inventory/templates",
            json={
                "name": f"int-slow-tpl-{suffix}",
                "template_type": "device",
                "driver_id": driver_id,
                "vendor": "Integration",
                "model": "Slow",
                "sections": [{"name": "General", "fields": [field]}],
            },
        )
        assert template.status_code == 201, template.text
        template_id = template.json()["id"]
        created = await admin_client.post(
            "/inventory/devices",
            json={
                "name": f"int-slow-dev-{suffix}",
                "template_id": template_id,
                "topology_type": "PHYSICAL",
                "status": "AVAILABLE",
                "field_data": {"model": "test"},
            },
        )
        assert created.status_code == 201, created.text
        device_id = created.json()["id"]
        yield device_id
    finally:
        if device_id is not None:
            await delete_device_checked(admin_client, device_id)
        if template_id is not None:
            await admin_client.delete(f"/inventory/templates/{template_id}")
        if driver_id is not None:
            await admin_client.delete(f"/inventory/drivers/{driver_id}")


async def _add_versions(admin_client, device_id: str, *names: str) -> list[str]:
    ids = []
    for name in names:
        version = await admin_client.post(
            f"/inventory/devices/{device_id}/config-versions",
            json={"config": {"hostname": f"int-{name}"}},
        )
        assert version.status_code == 201, version.text
        ids.append(version.json()["id"])
    return ids


@contextlib.asynccontextmanager
async def _applying(admin_client, device_id: str, version_id: str):
    """An immediate apply as a task, entered once execution says its run is RUNNING."""
    apply = asyncio.create_task(
        admin_client.post(f"/inventory/devices/{device_id}/config-versions/{version_id}/apply")
    )
    try:
        deadline = time.monotonic() + 9
        while True:
            runs = await admin_client.get("/execution/runs", params={"device_id": device_id})
            assert runs.status_code == 200, runs.text
            if [run["status"] for run in runs.json()["items"]] == ["RUNNING"]:
                break
            assert time.monotonic() < deadline and not apply.done(), runs.json()
            await asyncio.sleep(0.2)
        yield apply
    finally:
        if not apply.done():
            await asyncio.wait([apply])


async def test_a_second_configure_of_a_busy_device_is_refused(admin_client, slow_device):
    """CFG-EXEC-22 (issue #2296) through the gateway, inventory, and execution: while one
    configure of a device runs, an immediate apply of another version is answered that
    nothing was sent, writes no run, and leaves the current version to the first."""
    versions = f"/inventory/devices/{slow_device}/config-versions"
    ids = await _add_versions(admin_client, slow_device, "a", "b")
    async with _applying(admin_client, slow_device, ids[0]) as first:
        second = await admin_client.post(f"{versions}/{ids[1]}/apply")
        assert second.status_code == 200, second.text
        assert (second.json()["status"], second.json()["run_id"]) == ("failed", None)
        assert "so this one was not sent" in second.json()["error"]

        answer = await first
        assert answer.json()["status"] == "success", answer.text
    runs = await admin_client.get("/execution/runs", params={"device_id": slow_device})
    assert [run["status"] for run in runs.json()["items"]] == ["SUCCESS"]
    listing = await admin_client.get(versions)
    assert listing.json()["current_config_version_id"] == ids[0]


async def test_an_apply_whose_device_is_deleted_while_it_runs_names_its_run(
    admin_client, slow_device
):
    """CFG-APPLY-2 (issue #2629): the device and its versions are deleted while the driver
    works. The apply still answers how the run ended, and names the run execution stores."""
    (version_id,) = await _add_versions(admin_client, slow_device, "a")
    device = f"/inventory/devices/{slow_device}"
    async with _applying(admin_client, slow_device, version_id) as apply:
        await delete_device_checked(admin_client, slow_device)
        assert not apply.done()
        answer = await apply
    assert answer.status_code == 200, answer.text
    runs = await admin_client.get("/execution/runs", params={"device_id": slow_device})
    (run,) = runs.json()["items"]
    assert run["status"] == "SUCCESS"
    assert answer.json() == {
        "version_id": version_id,
        "run_id": run["id"],
        "status": "success",
        "error": None,
    }
    assert (await admin_client.get(device)).status_code == 404
    again = await admin_client.post(f"{device}/config-versions/{version_id}/apply")
    assert (again.status_code, again.json()) == (404, {"detail": "Device not found"})
