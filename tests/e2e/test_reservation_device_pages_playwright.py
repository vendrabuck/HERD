"""Playwright e2e: the holder of a reservation opens their dynamic instance's page from the
reservation's dialog (issue #2582, RES-VIEW-12).

A regular user's Inventory page lists devices under test only (INV-VIS-4), so it never
shows the machine a dynamic request created for them, although they may read it while
their reservation holds it (INV-VIS-9). A regular user books one instance of the
hardware-free `drivers/mock_hypervisor` recipe; once it is ACTIVE:

- the instance's name on the dialog's Details tab is a link, and a click opens its page;
- its name on the Inventory tab is a link too, reached and opened by the keyboard alone;
- an admin's dialog on the same reservation links it as well;
- the user's Inventory page does not list it.

After the release destroys the instance, the same dialog still names it and links nothing
on either tab. Self-seeds, and tears down, as `test_deleted_device_names_playwright` does.
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, pw_api, pw_login
from .test_deleted_device_names_playwright import _register, _seed, _until

pytestmark = pytest.mark.timeout(240)


def _open_dialog(page, purpose: str):
    page.goto(f"{HOST_BASE_URL}/reservations")
    page.locator("tr", has_text=purpose).click()
    dialog = page.locator("dialog[open]")
    expect(dialog).to_have_accessible_name("Reservation")
    return dialog


def _expect_page_of(page, device: dict) -> None:
    expect(page).to_have_url(f"{HOST_BASE_URL}/inventory/{device['id']}")
    expect(page.get_by_role("heading", name=device["name"])).to_be_visible()
    expect(page.get_by_text("Device not found")).to_have_count(0)


def _tab_to(page, link) -> None:
    for _ in range(60):
        page.keyboard.press("Tab")
        if link.evaluate("el => el === document.activeElement"):
            return
    raise AssertionError("Tab never reached the link")


def test_the_holder_opens_their_instances_page_and_an_ended_reservation_offers_none(
    pw_page, pw_contexts
):
    admin = pw_page
    pw_login(admin)
    suffix = uuid.uuid4().hex[:8]
    purpose = f"pw-device-pages-{suffix}"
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
        device = pw_api(user, "GET", f"/inventory/devices/{device_id}").json()

        # --- The Details tab, by a click ---
        dialog = _open_dialog(user, purpose)
        dialog.get_by_role("listitem").get_by_role("link", name=device["name"], exact=True).click()
        _expect_page_of(user, device)

        # --- The Inventory tab, by the keyboard alone ---
        dialog = _open_dialog(user, purpose)
        dialog.get_by_role("button", name="Inventory", exact=True).click()
        link = dialog.get_by_role("link", name=device["name"], exact=True)
        expect(link).to_be_visible()
        expect(dialog).not_to_contain_text(device_id[:8])
        _tab_to(user, link)
        user.keyboard.press("Enter")
        _expect_page_of(user, device)

        # --- The user's Inventory page does not list it ---
        with user.expect_response(lambda r: "/api/inventory/devices?" in r.url) as listing:
            user.goto(f"{HOST_BASE_URL}/inventory")
        assert device_id not in {d["id"] for d in listing.value.json()["items"]}

        # --- An admin's dialog on the same reservation ---
        admin.goto(f"{HOST_BASE_URL}/reservations/calendar")
        admin.get_by_title(re.compile(re.escape(f": {purpose}") + "$")).first.click()
        link = admin.locator("dialog[open]").get_by_role("link", name=device["name"], exact=True)
        expect(link).to_have_attribute("href", f"/inventory/{device_id}")

        # --- The ended reservation names the instance and links nothing ---
        pw_api(user, "PUT", f"{path}/release")
        _until(device_gone, bool, "the instance device was not deleted")
        with user.expect_response(lambda r: r.url.endswith("/api/inventory/devices/batch")):
            dialog = _open_dialog(user, purpose)
        expect(dialog.get_by_role("listitem").filter(has_text=device["name"])).to_have_count(1)
        expect(dialog.get_by_role("link")).to_have_count(0)
        with user.expect_response(lambda r: r.url.endswith(f"/devices/{device_id}")) as read:
            dialog.get_by_role("button", name="Inventory", exact=True).click()
        assert read.value.status == 404
        expect(dialog.get_by_text(device["name"], exact=True)).to_be_visible()
        expect(dialog.get_by_role("link")).to_have_count(0)
    finally:
        if path is not None:
            pw_api(admin, "DELETE", path, allow_errors=True)
        if device_id is not None:
            _until(device_gone, bool, "the instance device was not deleted", timeout=30.0)
        for made_path in reversed(made):
            pw_api(admin, "DELETE", made_path, allow_errors=True)
