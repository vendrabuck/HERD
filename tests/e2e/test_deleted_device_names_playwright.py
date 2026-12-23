"""Playwright e2e: a deleted device keeps its name on a past reservation (issue #2150).

Execution deletes every dynamic instance's device when its reservation ends, so before
#2150 no screen could name it again: the owner's dialog read `Hidden device`, an admin's
calendar row `Unknown device`, and the report the first 8 characters of its id.

A regular user books one dynamic instance and releases it; once the device is gone from
inventory, the user's reservation dialog names it in the Devices list, the Activity table,
and the Inventory tab (RES-VIEW-10), and an admin's calendar row (RES-CAL-6) and
utilization report (OPS-REPORT-25) name it too. The user's own calendar leaves the
reservation out, as it did before, since one of its devices is not visible to them
(RES-CAL-3).

Self-seeds, as the admin: a secret, the checked-in mock hypervisor recipe, a hypervisor and
dynamic template opened to the user through a device group, and a fresh role="user" account
(auth has no user delete, so the marker-named account persists). Teardown releases the
reservation, waits for the instance device to go, and deletes the rest.
"""

import io
import re
import tarfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, pw_api, pw_login

_MOCK_HYPERVISOR = Path(__file__).resolve().parents[2] / "drivers" / "mock_hypervisor"


def _recipe_tarball() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name in ("driver.py", "driver_metadata.json"):
            tf.add(_MOCK_HYPERVISOR / name, arcname=name)
    return buf.getvalue()


def _register(suffix: str) -> tuple[str, str]:
    email, password = f"e2e-2150-{suffix}@example.com", f"e2e-2150-{suffix}-pw1!"
    with httpx.Client(verify=False, timeout=30.0) as client:
        resp = client.post(
            f"{HOST_BASE_URL}/api/auth/register",
            json={"email": email, "username": f"e2e-2150-{suffix}", "password": password},
        )
    if resp.status_code == 409:
        pytest.skip("local registration disabled (AUTH_METHOD=ldap); cannot provision a user")
    assert resp.status_code == 201, resp.text
    return email, password


def _until(read, done, what: str, *, timeout: float = 60.0):
    deadline = time.monotonic() + timeout
    while not done(value := read()):
        assert time.monotonic() < deadline, f"{what}: {value}"
        time.sleep(0.5)
    return value


def _report_card(page, title: str):
    """The report page's card with this title: the block around its heading's row."""
    return page.get_by_role("heading", name=title, exact=True).locator("xpath=../..")


def _seed(admin, suffix: str, user_id: str, made: list[str]) -> str:
    """The dynamic template's id; every object made is appended to `made` as its path."""

    def make(path: str, **request) -> str:
        new_id = pw_api(admin, "POST", path, **request).json()["id"]
        made.append(f"{path}/{new_id}")
        return new_id

    user_group = make("/auth/groups", json={"name": f"pw-2150-ug-{suffix}", "description": "e2e"})
    pw_api(admin, "POST", f"/auth/groups/{user_group}/members/bulk", json={"user_ids": [user_id]})
    device_group = make(
        "/inventory/device-groups", json={"name": f"pw-2150-dg-{suffix}", "description": "e2e"}
    )
    pw_api(
        admin,
        "POST",
        f"/inventory/device-groups/{device_group}/permissions/bulk",
        json={"user_group_ids": [user_group]},
    )
    secret = make(
        "/secrets/secrets",
        json={
            "name": f"pw-2150-secret-{suffix}",
            "type": "password",
            "data": {"username": "svc", "password": "pw-2150-password"},
        },
    )
    hypervisor = make(
        "/inventory/hypervisors",
        json={
            "name": f"pw-2150-hv-{suffix}",
            "endpoint": "https://mock-hv.example:8006",
            "hypervisor_type": "mock",
            "secret_id": secret,
            "device_group_id": device_group,
        },
    )
    driver = make(
        "/inventory/drivers",
        files={"file": ("mock_hv.tar.gz", _recipe_tarball(), "application/gzip")},
        data={"name": f"pw-2150-hv-driver-{suffix}", "connection_type": "Hypervisor"},
    )
    return make(
        "/inventory/templates",
        json={
            "name": f"pw-2150-tmpl-{suffix}",
            "template_type": "dynamic",
            "driver_id": driver,
            "hypervisor_id": hypervisor,
            "vendor": "PlaywrightVendor",
            "model": "MockInstance",
            "sections": [
                {
                    "name": "Instance",
                    "fields": [
                        {"key": "image", "label": "Image", "type": "string", "default": "ubuntu"}
                    ],
                }
            ],
        },
    )


@pytest.mark.timeout(240)
def test_a_deleted_devices_name_stays_on_the_dialog_the_calendar_and_the_report(
    pw_page, pw_contexts
):
    admin = pw_page
    pw_login(admin)
    suffix = uuid.uuid4().hex[:8]
    purpose = f"pw-deleted-names-{suffix}"
    email, password = _register(suffix)
    user = pw_contexts.new(ignore_https_errors=True).new_page()
    pw_login(user, email, password)
    made: list[str] = []
    path = device_id = None

    def device_gone() -> bool:
        read = pw_api(admin, "GET", f"/inventory/devices/{device_id}", allow_errors=True)
        return read.status_code == 404

    try:
        template = _seed(admin, suffix, pw_api(user, "GET", "/auth/me").json()["id"], made)
        now = datetime.now(timezone.utc)
        booked = pw_api(
            user,
            "POST",
            "/reservations/",
            json={
                "device_ids": [],
                "dynamic_requests": [{"template_id": template}],
                "purpose": purpose,
                "start_time": now.isoformat(),
                "end_time": (now + timedelta(hours=1)).isoformat(),
            },
        ).json()
        path = f"/reservations/{booked['id']}"
        active = _until(
            lambda: pw_api(user, "GET", path).json(),
            lambda r: r["status"] == "ACTIVE",
            "the reservation never became ACTIVE",
        )
        (device_id,) = active["device_ids"]
        name = pw_api(user, "GET", f"/inventory/devices/{device_id}").json()["name"]
        pw_api(user, "PUT", f"{path}/release")
        _until(device_gone, bool, "the instance device was not deleted")

        # --- The owner's dialog ---
        user.goto(f"{HOST_BASE_URL}/reservations")
        user.locator("tr", has_text=purpose).click()
        dialog = user.locator("dialog[open]")
        expect(dialog).to_have_accessible_name("Reservation")
        expect(dialog.get_by_role("listitem").filter(has_text=name)).to_have_count(1)
        expect(dialog.get_by_role("cell", name=name, exact=True)).to_be_visible()
        dialog.get_by_role("button", name="Inventory", exact=True).click()
        expect(dialog.get_by_role("button", name=re.compile(re.escape(name)))).to_be_visible()
        expect(dialog).not_to_contain_text("Hidden device")
        expect(dialog).not_to_contain_text(device_id[:8])

        # --- The owner's calendar does not hold the row (RES-CAL-3) ---
        with user.expect_response(lambda r: "/api/reservations/calendar" in r.url) as calendar:
            user.goto(f"{HOST_BASE_URL}/reservations/calendar")
        assert booked["id"] not in {r["id"] for r in calendar.value.json()}

        # --- The admin's calendar row, and the dialog behind it ---
        admin.goto(f"{HOST_BASE_URL}/reservations/calendar")
        timeline = admin.locator(".min-w-\\[800px\\]")
        expect(timeline.get_by_title(name, exact=True)).to_have_text(name)
        timeline.get_by_title(re.compile(re.escape(f": {purpose}") + "$")).click()
        dialog = admin.locator("dialog[open]")
        expect(dialog.get_by_role("listitem").filter(has_text=name)).to_have_count(1)

        # --- The admin's report: the by-device, activity, and purpose tables ---
        admin.goto(f"{HOST_BASE_URL}/reporting")
        cell = re.compile("^" + re.escape(name))
        expect(_report_card(admin, "By Device").get_by_role("cell", name=cell)).to_have_count(1)
        activity = admin.get_by_role("table", name="Activity by device", exact=True)
        expect(activity.get_by_role("cell", name=cell)).to_have_count(1)
        # The purpose table draws its top 10 rows by hours until "Show all" is clicked, and
        # an instance that lived a second sorts below ten others on a stack with a history.
        # The cards are drawn together, so the button is there by now if it ever will be.
        purpose_mix = _report_card(admin, "Purpose Mix - By Device")
        show_all = purpose_mix.get_by_role("button", name=re.compile("^Show all"))
        if show_all.count():
            show_all.click()
        expect(purpose_mix.get_by_role("cell", name=cell)).to_have_count(1)
        expect(admin.locator("body")).not_to_contain_text(device_id[:8])
    finally:
        if path is not None:
            pw_api(admin, "DELETE", path, allow_errors=True)
        if device_id is not None:
            _until(device_gone, bool, "the instance device was not deleted", timeout=30.0)
        for made_path in reversed(made):
            pw_api(admin, "DELETE", made_path, allow_errors=True)
