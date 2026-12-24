"""Playwright e2e: the report's By Template card says its read failed (issue #2229).

The card is built in the browser from the report and a read of the report's devices
(`POST /api/inventory/devices/batch`). When that read had failed, every hour stood under one
row, `Unknown`, which was also the row of a deleted device, and nothing said why
(OPS-REPORT-26).

An admin books two devices of a template of its own, releases the reservation, and deletes
one of the devices. With the devices read answered 503 in the browser, the card must show
`Could not load the report's devices.` with the reason and Retry, no table, and a disabled
Download CSV. After Retry reaches the stack, the live device is under its template, the
deleted one under `Deleted devices`, no row reads `Unknown`, and the CSV holds the rows.

Everything is the test's own, made through the API and deleted in a finally, the
reservation first and the devices before their template.
"""

import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, driver_tarball, log_cleanup_failure, pw_api, pw_login

WAIT_MS = 15_000
BATCH_PATH = "/api/inventory/devices/batch"
INJECTED_DETAIL = "injected by the #2229 e2e test"
FAILED_TEXT = f"Could not load the report's devices. {INJECTED_DETAIL}"
RETRY_NAME = "Retry loading the report's devices"


def _seed(page, seed: list[str], suffix: str) -> tuple[str, list[str]]:
    """The template's name and two devices of it, released from one past reservation. Each
    path is appended to `seed` as soon as its object exists."""

    def make(path: str, **request) -> str:
        new_id = pw_api(page, "POST", path, **request).json()["id"]
        seed.append(f"{path.rstrip('/')}/{new_id}")
        return new_id

    driver = make(
        "/inventory/drivers",
        files={"file": ("report-driver.tar.gz", driver_tarball(), "application/gzip")},
        data={"name": f"e2e-2229-driver-{suffix}", "connection_type": "Management"},
    )
    template_name = f"e2e-2229-template-{suffix}"
    template = make(
        "/inventory/templates",
        json={
            "name": template_name,
            "template_type": "device",
            "driver_id": driver,
            "vendor": "e2e",
            "model": "report",
            "sections": [{"name": "General", "fields": []}],
        },
    )
    devices = [
        make(
            "/inventory/devices",
            json={
                "name": f"e2e-2229-device-{n}-{suffix}",
                "template_id": template,
                "topology_type": "PHYSICAL",
            },
        )
        for n in (1, 2)
    ]
    now = datetime.now(timezone.utc)
    reservation = make(
        "/reservations/",
        json={
            "device_ids": devices,
            "purpose": f"e2e-2229-{suffix}",
            "start_time": now.isoformat(),
            "end_time": (now + timedelta(hours=1)).isoformat(),
        },
    )
    pw_api(page, "PUT", f"/reservations/{reservation}/release")
    return template_name, devices


def test_a_failed_devices_read_shows_an_error_and_retry_shows_the_templates(pw_page):
    pw_login(pw_page)
    seed: list[str] = []
    refused: list[str] = []

    def refuse(route):
        refused.append(route.request.post_data or "")
        route.fulfill(status=503, json={"detail": INJECTED_DETAIL})

    try:
        template_name, (kept, deleted) = _seed(pw_page, seed, uuid.uuid4().hex[:8])
        pw_api(pw_page, "DELETE", f"/inventory/devices/{deleted}")
        seed.remove(f"/inventory/devices/{deleted}")

        pw_page.route(f"**{BATCH_PATH}", refuse)
        pw_page.goto(f"{HOST_BASE_URL}/reporting")
        card = pw_page.get_by_role("heading", name="By Template", exact=True).locator("xpath=../..")
        csv = card.get_by_role("button", name="Download CSV", exact=True)
        # The alert waits for the report, for the request, and for its one automatic retry.
        alert = card.get_by_role("alert")
        expect(alert).to_contain_text(FAILED_TEXT, timeout=WAIT_MS)
        # Read together: a report of more than 500 devices asks in several requests.
        asked = " ".join(refused)
        assert kept in asked and deleted in asked, refused
        expect(card.get_by_role("table")).to_have_count(0)
        expect(card).not_to_contain_text("Unknown")
        expect(csv).to_be_disabled()
        # Only this read failed: the report's other tables are there.
        by_device = pw_page.get_by_role("heading", name="By Device", exact=True)
        expect(by_device.locator("xpath=../..").get_by_role("table")).to_be_visible()

        pw_page.unroute(f"**{BATCH_PATH}", refuse)
        with pw_page.expect_response(
            lambda r: r.url.endswith(BATCH_PATH) and r.request.method == "POST"
        ) as answered:
            card.get_by_role("button", name=RETRY_NAME, exact=True).click()
        assert answered.value.status == 200, answered.value.status
        rows = card.get_by_role("row")
        own = rows.filter(has=pw_page.get_by_role("cell", name=template_name, exact=True))
        expect(own).to_have_count(1, timeout=WAIT_MS)
        expect(own.get_by_role("cell").nth(2)).to_have_text("1")
        gone = card.get_by_role("cell", name="Deleted devices", exact=True)
        expect(gone).to_have_count(1)
        expect(card.get_by_role("cell", name="Unknown", exact=True)).to_have_count(0)
        expect(alert).to_have_count(0)

        expect(csv).to_be_enabled()
        with pw_page.expect_download() as download:
            csv.click()
        text = Path(download.value.path()).read_text()
        names = [line.split(",")[0] for line in text.splitlines()]
        assert names[0] == "template_name", text
        assert names.count(template_name) == 1, text
        assert names.count("Deleted devices") == 1, text
        assert "Unknown" not in names, text
    finally:
        pw_page.unroute(f"**{BATCH_PATH}")
        for path in reversed(seed):
            resp = pw_api(pw_page, "DELETE", path, allow_errors=True)
            kind, object_id = path.rsplit("/", 1)
            log_cleanup_failure(kind, object_id, resp)
