"""Playwright e2e: a regular user reads device NAMES on their reservation (issue #2141).

Before #2141 a regular user's reservation screens named devices from the walk of
`GET /inventory/devices`, which gives a non-admin visible DUTs only (INV-VIS-4), so a
switch granted to their group was shown as the first 8 characters of its id on the
calendar's row, on a Routes tab hop and route card, and on the Inventory tab's
`Connected To` column. The screens now complete the walk with one batch read of the
ids it lacks (RES-VIEW-5, RES-VIEW-8, RES-CAL-6), and the Inventory tab names the far
end of a cable that read does not name, a switch the user may not see, from the
reservation-scoped read of the device's cable far ends (RES-VIEW-9): by name, as plain
text, not a link to a page they could not open. No part of any id is shown. A second
regular user in the same group, who does not own the reservation, opens it from the
calendar: their Inventory tab never sends the scoped read, and the switch neither of
them may see reads `Hidden device`, never its name and never its id.

Self-seeds, as the admin: a mock L1 driver and template with two switches, a bare
Management driver and template with two DUTs and a port template, a port on each DUT,
cables (DUT A eth0 and DUT B eth0 to the granted switch, DUT A eth1 to the other), a
fresh role="user" account and a second one (self-registered; auth has no user delete,
so the marker-named accounts persist), and a user group holding both and a device group
granting it the two DUTs and the first switch. The first user books all three for the
coming hour, with no topology, and reads the calendar, then the reservation's Routes and
Inventory tabs; then the second user reads the Inventory tab.
Each read waits for the batch request it depends on before it asserts. Teardown follows
the contract: cancel the reservation, then delete the cables, the devices, and the rest.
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

_MOCK_L1_DIR = Path(__file__).resolve().parents[2] / "drivers" / "mock_l1"

# The words for a device the viewer may not see (frontend/src/lib/deviceLabels.ts):
# never shown on the owner's Inventory tab while the reservation-scoped read answers,
# and what anyone else's tab shows for the switch neither may see.
HIDDEN_DEVICE = "Hidden device"

CABLE_PEER_NAMES = "/cable-peer-names"


def _mock_l1_tarball() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name in ("driver.py", "driver_metadata.json"):
            tf.add(_MOCK_L1_DIR / name, arcname=name)
    return buf.getvalue()


def _dut_driver_tarball() -> bytes:
    body = b"class Driver:\n    pass\n"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo("driver.py")
        info.size = len(body)
        tf.addfile(info, io.BytesIO(body))
    return buf.getvalue()


def _register_regular_user(suffix: str) -> tuple[str, str]:
    email = f"e2e-names-{suffix}@example.com"
    password = f"e2e-names-{suffix}-pw1!"
    with httpx.Client(verify=False, timeout=30.0) as client:
        resp = client.post(
            f"{HOST_BASE_URL}/api/auth/register",
            json={"email": email, "username": f"e2e-names-{suffix}", "password": password},
        )
    if resp.status_code == 409:
        pytest.skip("local registration disabled (AUTH_METHOD=ldap); cannot provision a user")
    assert resp.status_code == 201, resp.text
    return email, password


def _template(admin, name: str, driver_id: str | None, model: str, kind: str = "device") -> dict:
    body: dict = {
        "name": name,
        "template_type": kind,
        "sections": [{"name": "General", "fields": []}],
    }
    if kind == "device":
        body.update(
            {
                "driver_id": driver_id,
                "vendor": "PlaywrightVendor",
                "model": model,
                "sections": [
                    {
                        "name": "General",
                        "fields": [{"key": "model", "label": "Model", "type": "string"}],
                    }
                ],
            }
        )
    return pw_api(admin, "POST", "/inventory/templates", json=body).json()


def _device(admin, name: str, template_id: str) -> dict:
    return pw_api(
        admin,
        "POST",
        "/inventory/devices",
        json={
            "name": name,
            "template_id": template_id,
            "topology_type": "PHYSICAL",
            "status": "AVAILABLE",
            "field_data": {"model": "test"},
        },
    ).json()


def _delete_device_when_free(admin, device_id: str, *, timeout: float = 20.0) -> None:
    """Delete a device, again while the cancelled booking still holds it (409)."""
    deadline = time.monotonic() + timeout
    while True:
        resp = pw_api(admin, "DELETE", f"/inventory/devices/{device_id}", allow_errors=True)
        if resp.status_code != 409 or time.monotonic() > deadline:
            assert resp.status_code in (204, 404), resp.text
            return
        time.sleep(0.5)


def _is_batch(response) -> bool:
    return (
        response.request.method == "POST"
        and response.url.endswith("/api/inventory/devices/batch")
        and response.status == 200
    )


def _is_scoped(reservation_id: str, device_id: str):
    path = f"/api/reservations/{reservation_id}/devices/{device_id}/cable-peer-names"

    def match(response) -> bool:
        return (
            response.request.method == "GET"
            and response.url.endswith(path)
            and response.status == 200
        )

    return match


def test_a_regular_user_reads_device_names_on_the_calendar_routes_and_inventory_tabs(
    pw_page, pw_contexts
):
    admin = pw_page
    pw_login(admin)
    suffix = uuid.uuid4().hex[:8]
    email, password = _register_regular_user(suffix)
    other_email, other_password = _register_regular_user(f"{suffix}-b")

    created: dict = {"devices": [], "connections": [], "templates": [], "drivers": []}
    user = stranger = None
    reservation_id = None
    try:
        # --- Seed, as the admin ---
        files = {"file": ("mock_l1.tar.gz", _mock_l1_tarball(), "application/gzip")}
        l1_driver = pw_api(
            admin,
            "POST",
            "/inventory/drivers",
            files=files,
            data={
                "name": f"pw-2141-l1-{suffix}",
                "connection_type": "Layer 1 Switch",
                "description": "device names e2e L1 driver",
            },
        ).json()["id"]
        created["drivers"].append(l1_driver)
        files = {"file": ("dut.tar.gz", _dut_driver_tarball(), "application/gzip")}
        dut_driver = pw_api(
            admin,
            "POST",
            "/inventory/drivers",
            files=files,
            data={
                "name": f"pw-2141-dut-{suffix}",
                "connection_type": "Management",
                "description": "device names e2e DUT driver",
            },
        ).json()["id"]
        created["drivers"].append(dut_driver)
        l1_template = _template(admin, f"pw-2141-l1-tmpl-{suffix}", l1_driver, "MockL1")["id"]
        dut_template = _template(admin, f"pw-2141-dut-tmpl-{suffix}", dut_driver, "DUT")["id"]
        port_template = _template(admin, f"pw-2141-port-{suffix}", None, "", kind="port")["id"]
        created["templates"] += [l1_template, dut_template, port_template]

        granted = _device(admin, f"pw-2141-granted-sw-{suffix}", l1_template)
        ungranted = _device(admin, f"pw-2141-other-sw-{suffix}", l1_template)
        dut_a = _device(admin, f"pw-2141-dut-a-{suffix}", dut_template)
        dut_b = _device(admin, f"pw-2141-dut-b-{suffix}", dut_template)
        created["devices"] += [d["id"] for d in (granted, ungranted, dut_a, dut_b)]
        for dut, ports in ((dut_a, ("eth0", "eth1")), (dut_b, ("eth0",))):
            for port in ports:
                pw_api(
                    admin,
                    "POST",
                    f"/inventory/devices/{dut['id']}/ports",
                    json={"name": port, "template_id": port_template},
                )
        for a, a_port, b, b_port in (
            (dut_a, "eth0", granted, "p1"),
            (dut_b, "eth0", granted, "p2"),
            (dut_a, "eth1", ungranted, "p1"),
        ):
            created["connections"].append(
                pw_api(
                    admin,
                    "POST",
                    "/cabling/connections",
                    json={
                        "device_a_id": a["id"],
                        "port_a": a_port,
                        "device_b_id": b["id"],
                        "port_b": b_port,
                        "connection_type": "L1",
                    },
                ).json()["id"]
            )

        # --- The regular user, shown the two DUTs and the granted switch ---
        user = pw_contexts.new(ignore_https_errors=True).new_page()
        pw_login(user, email, password)
        me = pw_api(user, "GET", "/auth/me").json()
        assert me["role"] == "user"
        stranger = pw_contexts.new(ignore_https_errors=True).new_page()
        pw_login(stranger, other_email, other_password)
        other = pw_api(stranger, "GET", "/auth/me").json()
        assert other["role"] == "user"
        created["user_group"] = pw_api(
            admin,
            "POST",
            "/auth/groups",
            json={"name": f"pw-2141-ug-{suffix}", "description": "e2e"},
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
            json={"name": f"pw-2141-dg-{suffix}", "description": "e2e"},
        ).json()["id"]
        pw_api(
            admin,
            "POST",
            f"/inventory/device-groups/{created['device_group']}/devices/bulk",
            json={"device_ids": [dut_a["id"], dut_b["id"], granted["id"]]},
        )
        pw_api(
            admin,
            "POST",
            f"/inventory/device-groups/{created['device_group']}/permissions/bulk",
            json={"user_group_ids": [created["user_group"]]},
        )
        # The list the screens walk holds the DUTs and never the switch.
        listed = pw_api(user, "GET", "/inventory/devices?limit=500").json()["items"]
        assert granted["id"] not in {d["id"] for d in listed}

        now = datetime.now(timezone.utc)
        purpose = f"pw-device-names-{suffix}"
        reservation_id = pw_api(
            user,
            "POST",
            "/reservations/",
            json={
                "device_ids": [dut_a["id"], dut_b["id"], granted["id"]],
                "purpose": purpose,
                "start_time": now.isoformat(),
                "end_time": (now + timedelta(hours=1)).isoformat(),
            },
        ).json()["id"]
        ids = [d["id"][:8] for d in (granted, ungranted, dut_a, dut_b)]

        # --- The calendar: the granted switch's row carries its name ---
        with user.expect_response(_is_batch):
            user.goto(f"{HOST_BASE_URL}/reservations/calendar")
        timeline = user.locator(".min-w-\\[800px\\]")
        expect(timeline.get_by_text(granted["name"], exact=True)).to_be_visible()
        expect(timeline.get_by_title(granted["name"], exact=True)).to_have_count(1)
        for short in ids:
            expect(timeline).not_to_contain_text(short)

        # --- The reservation's Routes tab: the hop through the granted switch ---
        user.goto(f"{HOST_BASE_URL}/reservations")
        row = user.locator("tr", has_text=purpose)
        expect(row).to_be_visible()
        row.click()
        dialog = user.locator("dialog[open]")
        expect(dialog).to_have_accessible_name("Reservation")
        # The Devices list and the Activity table both name the switch.
        expect(dialog.get_by_role("listitem").filter(has_text=granted["name"])).to_have_count(1)
        expect(dialog.get_by_role("cell", name=granted["name"], exact=True)).to_be_visible()
        # The Routes tab asks the shared source for the same ids the dialog already
        # had named (the booked devices; the only hop is the switch), so it is named
        # from the cached batch answer with no new request.
        batch_posts: list[str] = []
        user.on(
            "request",
            lambda request: (
                batch_posts.append(request.url)
                if request.method == "POST" and request.url.endswith("/api/inventory/devices/batch")
                else None
            ),
        )
        dialog.get_by_role("button", name="Routes", exact=True).click()
        expect(dialog.get_by_text("Possible routes between these devices")).to_be_visible()
        # The switch heads the cards of its pairs and is the hop between the DUTs.
        expect(dialog.get_by_text(granted["name"], exact=True).first).to_be_visible()
        assert dialog.get_by_text(granted["name"], exact=True).count() >= 2
        assert batch_posts == []
        for short in ids:
            expect(dialog).not_to_contain_text(short)

        # --- The Inventory tab: DUT A's cables name the granted switch as a link, and
        # the switch the user may not see by name from the reservation-scoped read, as
        # text with no link; never Hidden device, never an id ---
        dialog.get_by_role("button", name="Inventory", exact=True).click()
        dut_a_row = dialog.get_by_role("button", name=re.compile(re.escape(dut_a["name"])))
        with user.expect_response(_is_scoped(reservation_id, dut_a["id"])):
            dut_a_row.click()
        expect(dialog.get_by_role("link", name=f"{granted['name']}, p1")).to_be_visible()
        expect(dialog.get_by_text(f"{ungranted['name']}, p1", exact=True)).to_be_visible()
        expect(
            dialog.get_by_role("link", name=re.compile(re.escape(ungranted["name"])))
        ).to_have_count(0)
        expect(dialog).not_to_contain_text(HIDDEN_DEVICE)
        for short in ids:
            expect(dialog).not_to_contain_text(short)
        # The switch is still one the user may not read: the name is all they got.
        assert (
            pw_api(
                user, "GET", f"/inventory/devices/{ungranted['id']}", allow_errors=True
            ).status_code
            == 404
        )

        # --- The second user, who does not own the reservation, opens it from the
        # calendar: their Inventory tab never sends the scoped read, and the switch
        # neither user may see reads Hidden device, never its name, never an id ---
        scoped_asked: list[str] = []
        stranger.on(
            "request",
            lambda request: (
                scoped_asked.append(request.url) if CABLE_PEER_NAMES in request.url else None
            ),
        )
        with stranger.expect_response(_is_batch):
            stranger.goto(f"{HOST_BASE_URL}/reservations/calendar")
        stranger_timeline = stranger.locator(".min-w-\\[800px\\]")
        stranger_timeline.get_by_title(re.compile(re.escape(f": {purpose}") + "$")).first.click()
        stranger_dialog = stranger.locator("dialog[open]")
        expect(stranger_dialog).to_have_accessible_name("Reservation")
        stranger_dialog.get_by_role("button", name="Inventory", exact=True).click()
        stranger_dialog.get_by_role("button", name=re.compile(re.escape(dut_a["name"]))).click()
        expect(stranger_dialog.get_by_role("link", name=f"{granted['name']}, p1")).to_be_visible()
        expect(stranger_dialog.get_by_text(f"{HIDDEN_DEVICE}, p1", exact=True)).to_be_visible()
        # Time for a read the tab would send once the batch read had answered.
        stranger.wait_for_timeout(1500)
        assert scoped_asked == []
        expect(stranger_dialog).not_to_contain_text(ungranted["name"])
        for short in ids:
            expect(stranger_dialog).not_to_contain_text(short)
    finally:
        if reservation_id and user is not None:
            pw_api(user, "DELETE", f"/reservations/{reservation_id}", allow_errors=True)
        for connection_id in created["connections"]:
            pw_api(admin, "DELETE", f"/cabling/connections/{connection_id}", allow_errors=True)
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
