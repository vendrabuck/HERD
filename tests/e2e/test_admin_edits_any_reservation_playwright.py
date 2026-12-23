"""Playwright e2e: an admin edits a regular user's ACTIVE reservation (issue #2164).

The owner decided on 2026-12-20 that an admin and a superadmin may make every edit of a
reservation its owner may, on any user's reservation, through the same screens
(RES-PATCH-2, RES-RELEASE-2, RES-CANCEL-6, RES-FORK-19, TOPO-UIFORK-11), and that a
regular user who does not own it sees no edit control.

Self-seeds, as the admin: a bare Management driver and template, three DUTs, two fresh
role="user" accounts (self-registered; auth has no user delete, so the marker-named
accounts persist), and a user group holding both and a device group granting it
DUTs A and B; DUT C is in no device group, so the first user cannot see it. The first
user draws a topology holding DUT A and books it for the coming two hours; the booking is
ACTIVE at once and its fork exists.

- The second regular user opens the reservation from the calendar and sees no Edit
  topology, Edit Resources, Release, or Cancel, and no Edit Schedule on the Schedule tab.
- The admin opens it from the Reservations page's All reservations view and sees all
  four. On the Schedule tab they shorten the end time; in the editor, opened from Edit
  topology, they commit the fork; in Edit Resources they add DUT B. Each change is read
  back through the owner's own `GET /reservations/{id}`. In the editor's palette and in
  Edit Resources, DUT C is marked with the reason and cannot be added, and DUT B can be
  (issue #2169, RES-PATCH-14, TOPO-UI-14).
- The owner opens Edit Resources on the same reservation and sees no mark.

Teardown follows the contract: the reservation is cancelled before the topology is
deleted through the checked helper, then the devices, templates, driver, and groups go.
"""

from __future__ import annotations

import io
import re
import tarfile
import time
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from playwright.sync_api import expect

from ..integration._topology_teardown import delete_topology_checked
from .conftest import HOST_BASE_URL, pw_api, pw_login, pw_token
from .editor_lab import StackApi

WAIT_MS = 15_000

# A local datetime-local value with no seconds part, built in the page so the
# browser's own time zone decides it (docs/specs/TESTING.md, datetime-local).
_LOCAL_INPUT_JS = """(iso) => {
  const d = new Date(iso);
  const pad = (n) => String(n).padStart(2, '0');
  return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()) +
    'T' + pad(d.getHours()) + ':' + pad(d.getMinutes());
}"""
# The instant the page sends for that value: exactly new Date(local).toISOString().
_LOCAL_TO_ISO_JS = "(local) => new Date(local).toISOString()"

EDIT_CONTROLS = ("Edit topology", "Edit Resources", "Release", "Cancel")


def _dut_driver_tarball() -> bytes:
    body = b"class Driver:\n    pass\n"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo("driver.py")
        info.size = len(body)
        tf.addfile(info, io.BytesIO(body))
    return buf.getvalue()


def _register_regular_user(suffix: str) -> tuple[str, str]:
    email = f"e2e-2164-{suffix}@example.com"
    password = f"e2e-2164-{suffix}-pw1!"
    with httpx.Client(verify=False, timeout=30.0) as client:
        resp = client.post(
            f"{HOST_BASE_URL}/api/auth/register",
            json={"email": email, "username": f"e2e-2164-{suffix}", "password": password},
        )
    if resp.status_code == 409:
        pytest.skip("local registration disabled (AUTH_METHOD=ldap); cannot provision a user")
    assert resp.status_code == 201, resp.text
    return email, password


def _delete_device_when_free(admin, device_id: str, *, timeout: float = 20.0) -> None:
    """Delete a device, again while the cancelled booking still holds it (409)."""
    deadline = time.monotonic() + timeout
    while True:
        resp = pw_api(admin, "DELETE", f"/inventory/devices/{device_id}", allow_errors=True)
        if resp.status_code != 409 or time.monotonic() > deadline:
            assert resp.status_code in (204, 404), resp.text
            return
        time.sleep(0.5)


def _open_from_all_reservations(page, reservation: dict):
    """The admin's way in: the Reservations page, All reservations, the row's button."""
    page.goto(f"{HOST_BASE_URL}/reservations")
    expect(page.get_by_role("button", name="New Reservation", exact=True)).to_be_visible(
        timeout=WAIT_MS
    )
    page.get_by_label("All reservations", exact=True).check()
    open_name = f"{reservation['id'][:8]}, open reservation: {reservation['purpose']}"
    page.get_by_role("button", name=open_name, exact=True).click()
    dialog = page.locator("dialog[open]")
    expect(dialog).to_have_accessible_name("Reservation", timeout=WAIT_MS)
    return dialog


def _is_patch_of(reservation_id: str):
    def match(response) -> bool:
        return response.request.method == "PATCH" and response.url.endswith(
            f"/api/reservations/{reservation_id}"
        )

    return match


def test_an_admin_edits_a_regular_users_active_reservation_and_another_user_cannot(
    pw_page, pw_contexts
):
    admin = pw_page
    pw_login(admin)
    suffix = uuid.uuid4().hex[:8]
    email, password = _register_regular_user(suffix)
    other_email, other_password = _register_regular_user(f"{suffix}-b")

    created: dict = {"devices": [], "templates": [], "drivers": []}
    owner = stranger = None
    reservation = None
    topology_id = None
    try:
        # --- Seed, as the admin ---
        files = {"file": ("dut.tar.gz", _dut_driver_tarball(), "application/gzip")}
        driver = pw_api(
            admin,
            "POST",
            "/inventory/drivers",
            files=files,
            data={
                "name": f"pw-2164-dut-{suffix}",
                "connection_type": "Management",
                "description": "admin edits e2e DUT driver",
            },
        ).json()["id"]
        created["drivers"].append(driver)
        template = pw_api(
            admin,
            "POST",
            "/inventory/templates",
            json={
                "name": f"pw-2164-dut-tmpl-{suffix}",
                "template_type": "device",
                "driver_id": driver,
                "vendor": "PlaywrightVendor",
                "model": "DUT",
                "sections": [
                    {
                        "name": "General",
                        "fields": [{"key": "model", "label": "Model", "type": "string"}],
                    }
                ],
            },
        ).json()["id"]
        created["templates"].append(template)
        dut_a, dut_b, dut_c = (
            pw_api(
                admin,
                "POST",
                "/inventory/devices",
                json={
                    "name": f"pw-2164-dut-{tag}-{suffix}",
                    "template_id": template,
                    "topology_type": "PHYSICAL",
                    "status": "AVAILABLE",
                    "field_data": {"model": "test"},
                },
            ).json()
            for tag in ("a", "b", "c")
        )
        created["devices"] += [dut_a["id"], dut_b["id"], dut_c["id"]]

        owner = pw_contexts.new(ignore_https_errors=True).new_page()
        pw_login(owner, email, password)
        me = pw_api(owner, "GET", "/auth/me").json()
        assert me["role"] == "user"
        stranger = pw_contexts.new(ignore_https_errors=True).new_page()
        pw_login(stranger, other_email, other_password)
        other = pw_api(stranger, "GET", "/auth/me").json()
        assert other["role"] == "user"
        created["user_group"] = pw_api(
            admin,
            "POST",
            "/auth/groups",
            json={"name": f"pw-2164-ug-{suffix}", "description": "e2e"},
        ).json()["id"]
        pw_api(
            admin,
            "POST",
            f"/auth/groups/{created['user_group']}/members/bulk",
            json={"user_ids": [me["id"], other["id"]]},
        )
        created["device_group"] = pw_api(
            admin,
            "POST",
            "/inventory/device-groups",
            json={"name": f"pw-2164-dg-{suffix}", "description": "e2e"},
        ).json()["id"]
        pw_api(
            admin,
            "POST",
            f"/inventory/device-groups/{created['device_group']}/devices/bulk",
            json={"device_ids": [dut_a["id"], dut_b["id"]]},
        )
        pw_api(
            admin,
            "POST",
            f"/inventory/device-groups/{created['device_group']}/permissions/bulk",
            json={"user_group_ids": [created["user_group"]]},
        )

        # --- The owner draws a topology of DUT A and books it ---
        topology_id = pw_api(
            owner, "POST", "/cabling/topologies", json={"name": f"pw-2164-topo-{suffix}"}
        ).json()["id"]
        pw_api(
            owner,
            "PUT",
            f"/cabling/topologies/{topology_id}",
            json={
                "canvas_data": {
                    "nodes": [
                        {
                            "id": "n-a",
                            "type": "deviceNode",
                            "position": {"x": 200, "y": 200},
                            "data": {"device": {"id": dut_a["id"]}},
                        }
                    ],
                    "edges": [],
                }
            },
        )
        now = datetime.now(timezone.utc)
        purpose = f"pw-admin-edits-{suffix}"
        reservation = pw_api(
            owner,
            "POST",
            "/reservations/",
            json={
                "device_ids": [dut_a["id"]],
                "topology_id": topology_id,
                "purpose": purpose,
                "start_time": now.isoformat(),
                "end_time": (now + timedelta(hours=2)).isoformat(),
            },
        ).json()
        assert reservation["status"] == "ACTIVE", reservation
        rid = reservation["id"]

        # --- The second regular user, from the calendar: no edit control ---
        stranger.goto(f"{HOST_BASE_URL}/reservations/calendar")
        timeline = stranger.locator(".min-w-\\[800px\\]")
        block = timeline.get_by_title(f"{me['username']}: {purpose}", exact=True).first
        expect(block).to_be_visible(timeout=WAIT_MS)
        block.click()
        stranger_dialog = stranger.locator("dialog[open]")
        expect(stranger_dialog).to_have_accessible_name("Reservation", timeout=WAIT_MS)
        expect(stranger_dialog).to_contain_text(purpose)
        for name in EDIT_CONTROLS:
            expect(stranger_dialog.get_by_role("button", name=name, exact=True)).to_have_count(0)
        stranger_dialog.get_by_role("button", name="Schedule", exact=True).click()
        expect(stranger_dialog.get_by_text("Created", exact=True)).to_be_visible()
        expect(
            stranger_dialog.get_by_role("button", name="Edit Schedule", exact=True)
        ).to_have_count(0)

        # --- The admin: every edit control on the owner's reservation ---
        dialog = _open_from_all_reservations(admin, reservation)
        for name in EDIT_CONTROLS:
            expect(dialog.get_by_role("button", name=name, exact=True)).to_be_visible()

        # 1. The end time, shortened by 30 minutes on the Schedule tab.
        dialog.get_by_role("button", name="Schedule", exact=True).click()
        dialog.get_by_role("button", name="Edit Schedule", exact=True).click()
        new_end = datetime.fromisoformat(
            reservation["end_time"].replace("Z", "+00:00")
        ) - timedelta(minutes=30)
        local = admin.evaluate(_LOCAL_INPUT_JS, new_end.isoformat())
        dialog.get_by_label("End time").fill(local)
        with admin.expect_response(_is_patch_of(rid), timeout=WAIT_MS) as patched:
            dialog.get_by_role("button", name="Save", exact=True).click()
        assert patched.value.status == 200, patched.value.text()
        sent_end = datetime.fromisoformat(
            admin.evaluate(_LOCAL_TO_ISO_JS, local).replace("Z", "+00:00")
        )
        stored = pw_api(owner, "GET", f"/reservations/{rid}").json()
        assert datetime.fromisoformat(stored["end_time"].replace("Z", "+00:00")) == sent_end
        assert stored["user_id"] == me["id"]

        # 2. The topology, committed from the editor opened by Edit topology.
        dialog = _open_from_all_reservations(admin, reservation)
        dialog.get_by_role("button", name="Edit topology", exact=True).click()
        admin.wait_for_url(f"**/topology/{topology_id}?reservationId={rid}", timeout=WAIT_MS)
        expect(admin.locator('[data-id="n-a"]')).to_be_visible(timeout=WAIT_MS)
        commit = admin.get_by_role("button", name="Commit to reservation", exact=True)
        expect(commit).to_be_enabled(timeout=WAIT_MS)
        expect(
            admin.get_by_text(
                "Only the reservation's owner or an admin can commit from this editor"
            )
        ).to_have_count(0)
        # The palette marks DUT C, which the owner cannot see, and only it (issue #2169).
        admin.get_by_label("Search devices", exact=True).fill(suffix)
        marked = admin.get_by_role("button", name=f"Add to canvas: {dut_c['name']}", exact=True)
        expect(marked).to_have_attribute("aria-disabled", "true", timeout=WAIT_MS)
        expect(marked).to_have_accessible_description(
            re.compile(rf"{re.escape(me['username'])}.? cannot see this device$")
        )
        expect(admin.locator('[draggable="false"]', has_text=dut_c["name"])).to_be_visible()
        addable = admin.get_by_role("button", name=f"Add to canvas: {dut_b['name']}", exact=True)
        expect(addable).to_be_visible()
        expect(addable).not_to_have_attribute("aria-disabled", "true")
        expect(admin.get_by_test_id("owner-access-notice")).to_have_count(0)
        with admin.expect_response(
            lambda r: (
                r.request.method == "POST" and r.url.endswith(f"/reservations/{rid}/fork/save")
            ),
            timeout=WAIT_MS,
        ) as saved:
            commit.click()
        assert saved.value.status == 200, saved.value.text()
        version = saved.value.json()["version_number"]
        expect(admin.get_by_text(f"Fork saved as v{version}", exact=True)).to_be_visible(
            timeout=WAIT_MS
        )
        fork = pw_api(owner, "GET", f"/reservations/{rid}/fork").json()
        assert max(v["version_number"] for v in fork["versions"]) == version

        # 3. The devices: DUT B added through Edit Resources.
        dialog = _open_from_all_reservations(admin, reservation)
        dialog.get_by_role("button", name="Edit Resources", exact=True).click()
        editor = admin.locator("dialog[open]").filter(has_text="Edit Reservation Devices")
        # Both free DUTs match the search; the one the owner cannot see is a marked row.
        editor.get_by_label("Search available devices").fill(suffix)
        reason = f"{me['username']} cannot see this device"
        row = editor.get_by_role("button", name=f"{dut_c['name']}: {reason}", exact=True)
        expect(row).to_be_visible(timeout=WAIT_MS)
        expect(row).to_have_attribute("aria-disabled", "true")
        expect(editor.get_by_role("button", name=f"Add {dut_c['name']}")).to_have_count(0)
        expect(editor.get_by_test_id("owner-access-notice")).to_have_count(0)
        editor.get_by_role("button", name=f"Add {dut_b['name']}").click()
        with admin.expect_response(_is_patch_of(rid), timeout=WAIT_MS) as patched:
            editor.get_by_role("button", name="Save Changes", exact=True).click()
        assert patched.value.status == 200, patched.value.text()
        stored = pw_api(owner, "GET", f"/reservations/{rid}").json()
        assert set(stored["device_ids"]) == {dut_a["id"], dut_b["id"]}
        assert stored["user_id"] == me["id"]
        assert stored["modified_by"] == pw_api(admin, "GET", "/auth/me").json()["id"]

        # --- The owner, on the same reservation: their own list never holds DUT C, no row
        # is marked, and the page does not ask what they can see ---
        asked: list[str] = []
        owner.on(
            "request",
            lambda r: asked.append(r.url) if r.url.endswith("/owner-device-access") else None,
        )
        owner.goto(f"{HOST_BASE_URL}/reservations")
        open_name = f"{rid[:8]}, open reservation: {purpose}"
        owner.get_by_role("button", name=open_name, exact=True).click()
        owner.locator("dialog[open]").get_by_role(
            "button", name="Edit Resources", exact=True
        ).click()
        editor = owner.locator("dialog[open]").filter(has_text="Edit Reservation Devices")
        expect(editor.get_by_text("Selected Devices (2)")).to_be_visible(timeout=WAIT_MS)
        editor.get_by_label("Search available devices").fill(suffix)
        expect(editor.get_by_text("No available devices found")).to_be_visible(timeout=WAIT_MS)
        expect(editor.get_by_text("cannot see this device")).to_have_count(0)
        expect(editor.get_by_test_id("owner-access-notice")).to_have_count(0)
        assert asked == []
    finally:
        if reservation is not None and owner is not None:
            pw_api(owner, "DELETE", f"/reservations/{reservation['id']}", allow_errors=True)
        try:
            if topology_id is not None:
                StackApi(pw_token(admin)).run_checked(delete_topology_checked, topology_id)
        finally:
            for device_id in created["devices"]:
                _delete_device_when_free(admin, device_id)
            for template_id in created["templates"]:
                pw_api(admin, "DELETE", f"/inventory/templates/{template_id}", allow_errors=True)
            for driver_id in created["drivers"]:
                pw_api(admin, "DELETE", f"/inventory/drivers/{driver_id}", allow_errors=True)
            if created.get("device_group"):
                pw_api(
                    admin,
                    "DELETE",
                    f"/inventory/device-groups/{created['device_group']}",
                    allow_errors=True,
                )
            if created.get("user_group"):
                pw_api(admin, "DELETE", f"/auth/groups/{created['user_group']}", allow_errors=True)
