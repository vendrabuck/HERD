"""Playwright e2e test for reserved against active device-hours (issue #1946).

The admin books two available exclusive devices through the API (and so owns the
reservation, ACTIVE from now), runs an execute on one of them through the API, and
waits until the reservations list answers at least one active device-hour for it.
Then, in the browser:

- the Reservations list's Activity cell shows `<A> of <R> h`, the figures the API's
  list item carries;
- the reservation's Details tab shows `<A> of <R> device-hours had activity through
  HERD`, the `Measured since` sentence, and a row per device; a long-running test
  declared there (anchored on the PUT's own response and read back through
  `GET /reservations/{id}`) shows `Long-running test declared` beside the figure;
- the Reporting page's "Activity through HERD" section has the admin's user row, a
  group row, and a row for each booked device, as `GET /reservations/reports/utilization`
  answers them.

Every figure the page shows is compared with an API read taken after the action that
set it, never with the UI's own acknowledgment. The test skips when fewer than two
devices are free (an unseeded stack has none) or the execute is refused. Its purpose
carries a per-run token, since a cancelled row stays in the list. Cleanup clears the
declaration if it is still set and cancels the reservation, even on failure, so the
stack is left as found but for one CANCELLED row (the teardown contract,
docs/specs/TESTING.md).
"""

import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, log_cleanup_failure, pw_api, pw_click_for_response, pw_login

WAIT_MS = 15000
# The event's trip from execution's outbox to the activity consumer, with room for a
# busy stack (the integration suite's bound).
ACTIVITY_WAIT_SECONDS = 25


def _free_devices(page, count: int) -> list[dict]:
    resp = pw_api(page, "GET", "/inventory/devices?limit=100&dut_only=true", allow_errors=True)
    if resp.status_code != 200:
        pytest.skip(f"cannot list devices: {resp.status_code}")
    payload = resp.json()
    items = payload.get("items", payload) if isinstance(payload, dict) else payload
    free = [d for d in items if d.get("status") == "AVAILABLE" and d.get("exclusive", True)]
    physical = [d for d in free if d.get("topology_type", "PHYSICAL") == "PHYSICAL"]
    if len(physical) < count:
        pytest.skip(f"fewer than {count} available exclusive physical devices to reserve")
    return physical[:count]


@pytest.fixture
def booked(pw_page):
    pw_login(pw_page)
    devices = _free_devices(pw_page, 2)
    now = datetime.now(timezone.utc)
    body = {
        "device_ids": [d["id"] for d in devices],
        "purpose": f"e2e activity {uuid.uuid4().hex[:8]}",
        "start_time": now.isoformat(),
        "end_time": (now + timedelta(hours=1)).isoformat(),
    }
    resp = pw_api(pw_page, "POST", "/reservations/", json=body, allow_errors=True)
    if resp.status_code != 201:
        pytest.skip(f"reservation create failed: {resp.status_code} {resp.text}")
    reservation = resp.json()
    try:
        assert reservation["status"] == "ACTIVE", reservation["status"]
        yield reservation, devices
    finally:
        try:
            path = f"/reservations/{reservation['id']}/long-running"
            cleared = pw_api(pw_page, "DELETE", path, allow_errors=True)
            if cleared.status_code not in (200, 409):
                log_cleanup_failure("long-running declaration", reservation["id"], cleared)
        finally:
            cancelled = pw_api(
                pw_page, "DELETE", f"/reservations/{reservation['id']}", allow_errors=True
            )
            log_cleanup_failure("reservation", reservation["id"], cancelled)


def _list_item(page, reservation: dict) -> dict:
    resp = pw_api(
        page,
        "GET",
        "/reservations/",
        params={"search": reservation["purpose"], "limit": 50},
    )
    (item,) = [i for i in resp.json()["items"] if i["id"] == reservation["id"]]
    return item


def _open_button(page, reservation: dict):
    name = f"{reservation['id'][:8]}, open reservation: {reservation['purpose']}"
    return page.get_by_role("button", name=name, exact=True)


def _activity_cell(page, reservation: dict):
    headers = page.get_by_role("columnheader").all_inner_texts()
    column = [h.strip().lower() for h in headers].index("activity")
    row = page.locator("table tbody tr").filter(has=_open_button(page, reservation))
    return row.locator("td").nth(column)


def _rows_named(page, table, name: str):
    """The rows of `table` with a cell whose whole text is `name`: an exact match, so
    `admin` is not `admin12` and `edge - 10.0.1.25` is not `edge - 10.0.1.250`."""
    return table.locator("tbody tr").filter(has=page.get_by_role("cell", name=name, exact=True))


def test_the_list_the_reservation_and_the_report_show_an_execute(pw_page, booked):
    page = pw_page
    reservation, devices = booked
    rid = reservation["id"]
    acted = devices[0]

    run = pw_api(
        page,
        "POST",
        "/execution/execute",
        json={
            "device_id": acted["id"],
            "action": "status",
            "user_id": reservation["user_id"],
            "reservation_id": rid,
        },
        allow_errors=True,
    )
    if run.status_code != 201:
        pytest.skip(f"execute refused: {run.status_code} {run.text}")

    deadline = time.monotonic() + ACTIVITY_WAIT_SECONDS
    item = _list_item(page, reservation)
    while item["activity"]["active_device_hours"] < 1 and time.monotonic() < deadline:
        time.sleep(0.5)
        item = _list_item(page, reservation)
    summary = item["activity"]
    assert summary["measured"] is True, summary
    assert summary["active_device_hours"] >= 1, summary
    active, reserved = summary["active_device_hours"], summary["reserved_device_hours"]

    # The list's Activity cell.
    page.goto(f"{HOST_BASE_URL}/reservations")
    expect(_open_button(page, reservation)).to_be_visible(timeout=WAIT_MS)
    expect(
        _activity_cell(page, reservation).get_by_text(f"{active} of {reserved} h", exact=True)
    ).to_be_visible(timeout=WAIT_MS)

    # The Details tab.
    _open_button(page, reservation).click()
    dialog = page.locator("dialog[open]")
    expect(dialog).to_have_accessible_name("Reservation", timeout=WAIT_MS)
    group = dialog.get_by_role("group", name="Activity through HERD", exact=True)
    own = pw_api(page, "GET", f"/reservations/{rid}/activity").json()
    expect(
        group.get_by_text(
            f"{own['active_device_hours']} of {own['reserved_device_hours']} device-hours had"
            " activity through HERD",
            exact=True,
        )
    ).to_be_visible(timeout=WAIT_MS)
    expect(group).to_contain_text(
        "HERD sees only actions taken through HERD; sessions opened directly on a device"
        " are not seen.",
        timeout=WAIT_MS,
    )
    expect(group.get_by_text("Measured since", exact=False)).to_be_visible(timeout=WAIT_MS)
    expect(group.locator("tbody tr")).to_have_count(2, timeout=WAIT_MS)

    # Declare a long-running test; it shows beside the figure.
    long_running = dialog.get_by_role("group", name="Long-running test", exact=True)
    saved = pw_click_for_response(
        page,
        long_running.get_by_role("button", name="Save long-running test", exact=True),
        "PUT",
        f"/reservations/{rid}/long-running",
    )
    assert saved.json()["long_running_declared_at"] is not None
    stored = pw_api(page, "GET", f"/reservations/{rid}").json()
    assert stored["long_running_declared_at"] == saved.json()["long_running_declared_at"]
    expect(group.get_by_text("Long-running test declared", exact=True)).to_be_visible(
        timeout=WAIT_MS
    )
    dialog.get_by_role("button", name="Close dialog", exact=True).click()
    expect(page.locator("dialog[open]")).to_have_count(0, timeout=WAIT_MS)

    # The Reporting page's activity section, against the API's answer for the same
    # 30-day window the page asks for by default.
    page.goto(f"{HOST_BASE_URL}/reporting")
    section = page.get_by_role("region", name="Activity through HERD", exact=True)
    expect(section).to_be_visible(timeout=WAIT_MS)
    now = datetime.now(timezone.utc)
    report = pw_api(
        page,
        "GET",
        "/reservations/reports/utilization",
        params={"start": (now - timedelta(days=30)).isoformat(), "end": now.isoformat()},
    ).json()["activity"]
    (user_row,) = [r for r in report["by_user"] if r["id"] == reservation["user_id"]]
    assert user_row["active_device_hours"] >= 1
    assert user_row["declared_long_running_device_hours"] >= 1
    assert report["by_group"], report
    by_user = section.get_by_role("table", name="Activity by user", exact=True)
    expect(_rows_named(page, by_user, user_row["name"])).to_have_count(1, timeout=WAIT_MS)
    by_group = section.get_by_role("table", name="Activity by group", exact=True)
    expect(by_group.locator("tbody tr")).to_have_count(len(report["by_group"]), timeout=WAIT_MS)
    by_device = section.get_by_role("table", name="Activity by device", exact=True)
    device_rows = {r["id"]: r for r in report["by_device"]}
    for device in devices:
        row = device_rows[device["id"]]
        assert row["name"] == device["name"]
        expect(_rows_named(page, by_device, device["name"])).to_have_count(1, timeout=WAIT_MS)
    assert device_rows[acted["id"]]["active_device_hours"] >= 1
    assert device_rows[devices[1]["id"]]["active_device_hours"] == 0
