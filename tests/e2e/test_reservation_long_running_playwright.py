"""Playwright e2e test for the holder's long-running test declaration (issue #1943).

The owner of an ACTIVE reservation opens it from the Reservations list, declares a
long-running test with a note on the Details tab, sees the declaration in the dialog
and the `Long-running test` badge in the list row, then clears it. Every write is
anchored on its own response (`pw_click_for_response`) and read back through the API
(`GET /reservations/{id}`), never taken from the UI's acknowledgment alone.

The reservation is booked through the API as the admin (who then owns it) on an
available exclusive device, starting now so it is ACTIVE; the test skips when no
device is free (an unseeded stack has none). Its purpose carries a per-run token,
since a cancelled row stays in the list, and the row is found by its open button's
exact accessible name (`<short id>, open reservation: <purpose>`). Cleanup clears the
declaration if it is still set and cancels the reservation, even on failure, so the
stack is left as found but for one CANCELLED row.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, log_cleanup_failure, pw_api, pw_click_for_response, pw_login

WAIT_MS = 15000
NOTE_LABEL = "Note (optional, up to 200 characters)"


def _free_device(page) -> dict:
    resp = pw_api(page, "GET", "/inventory/devices?limit=100&dut_only=true", allow_errors=True)
    if resp.status_code != 200:
        pytest.skip(f"cannot list devices: {resp.status_code}")
    payload = resp.json()
    items = payload.get("items", payload) if isinstance(payload, dict) else payload
    free = [d for d in items if d.get("status") == "AVAILABLE" and d.get("exclusive", True)]
    if not free:
        pytest.skip("no available exclusive device to reserve")
    return free[0]


@pytest.fixture
def active_reservation(pw_page):
    pw_login(pw_page)
    device = _free_device(pw_page)
    now = datetime.now(timezone.utc)
    body = {
        "device_ids": [device["id"]],
        "purpose": f"e2e long-running {uuid.uuid4().hex[:8]}",
        "start_time": now.isoformat(),
        "end_time": (now + timedelta(hours=1)).isoformat(),
    }
    resp = pw_api(pw_page, "POST", "/reservations/", json=body, allow_errors=True)
    if resp.status_code != 201:
        pytest.skip(f"reservation create failed: {resp.status_code} {resp.text}")
    reservation = resp.json()
    try:
        assert reservation["status"] == "ACTIVE", reservation["status"]
        yield reservation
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


def _stored(page, reservation: dict) -> tuple:
    body = pw_api(page, "GET", f"/reservations/{reservation['id']}").json()
    return body["long_running_declared_at"], body["long_running_note"]


def _open_button(page, reservation: dict):
    name = f"{reservation['id'][:8]}, open reservation: {reservation['purpose']}"
    return page.get_by_role("button", name=name, exact=True)


def _row(page, reservation: dict):
    return page.locator("table tbody tr").filter(has=_open_button(page, reservation))


def _open_detail(page, reservation: dict):
    _open_button(page, reservation).click()
    dialog = page.locator("dialog[open]")
    expect(dialog).to_have_accessible_name("Reservation", timeout=WAIT_MS)
    return dialog, dialog.get_by_role("group", name="Long-running test", exact=True)


def _close_detail(page, dialog) -> None:
    dialog.get_by_role("button", name="Close dialog", exact=True).click()
    expect(page.locator("dialog[open]")).to_have_count(0, timeout=WAIT_MS)


def test_the_owner_declares_and_clears_a_long_running_test(pw_page, active_reservation):
    page = pw_page
    reservation = active_reservation
    rid = reservation["id"]
    note = f"week-long soak {uuid.uuid4().hex[:6]}"
    assert _stored(page, reservation) == (None, None)

    page.goto(f"{HOST_BASE_URL}/reservations")
    expect(_open_button(page, reservation)).to_be_visible(timeout=WAIT_MS)
    expect(_row(page, reservation).get_by_text("Long-running test", exact=True)).to_have_count(0)

    dialog, group = _open_detail(page, reservation)
    expect(group.get_by_text("Not declared", exact=True)).to_be_visible(timeout=WAIT_MS)
    group.get_by_label(NOTE_LABEL, exact=True).fill(note)
    saved = pw_click_for_response(
        page,
        group.get_by_role("button", name="Save long-running test", exact=True),
        "PUT",
        f"/reservations/{rid}/long-running",
    )
    declared_at = saved.json()["long_running_declared_at"]
    assert declared_at is not None
    assert saved.json()["long_running_note"] == note
    assert _stored(page, reservation) == (declared_at, note)
    expect(group.get_by_text(note, exact=True)).to_be_visible(timeout=WAIT_MS)

    _close_detail(page, dialog)
    expect(_row(page, reservation).get_by_text("Long-running test", exact=True)).to_be_visible(
        timeout=WAIT_MS
    )

    dialog, group = _open_detail(page, reservation)
    pw_click_for_response(
        page,
        group.get_by_role("button", name="Clear long-running test", exact=True),
        "DELETE",
        f"/reservations/{rid}/long-running",
    )
    assert _stored(page, reservation) == (None, None)
    expect(group.get_by_text("Not declared", exact=True)).to_be_visible(timeout=WAIT_MS)
    _close_detail(page, dialog)
    expect(_row(page, reservation).get_by_text("Long-running test", exact=True)).to_have_count(
        0, timeout=WAIT_MS
    )
