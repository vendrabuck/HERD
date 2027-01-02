"""Playwright e2e: a reservation's dialog says how many of its instances are made while it
waits for them, and stops saying it once the reservation is ACTIVE (issue #2584,
RES-PROGRESS-6). The dialog is opened once and never reloaded."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from playwright.sync_api import expect

from .conftest import pw_login, pw_token
from .editor_lab import Cleanup, Lab, StackApi
from .test_live_edit_older_canvas_playwright import _dynamic_template, _wait_until
from .test_reservation_instances_playwright import WAIT_MS, _open_dialog

pytestmark = pytest.mark.timeout(300)

# Three calls of the recipe to an instance, so about 9 seconds each: longer than the
# dialog's time between two reads, so that it cannot miss a count.
SLOW = {"key": "mock_sleep_ms", "label": "Mock sleep ms", "type": "string", "default": "3000"}


def test_the_dialog_counts_the_instances_while_the_reservation_waits(pw_page):
    page = pw_page
    pw_login(page)
    api = StackApi(pw_token(page))
    lab = Lab(api, "progress")
    cleanup = Cleanup(api)
    made: list[str] = []
    try:
        template = _dynamic_template(lab, made, (SLOW,))
        purpose = lab.name("res")
        now = datetime.now(timezone.utc)
        rid = api.call(
            "POST",
            "/reservations/",
            json={
                "device_ids": [],
                "purpose": purpose,
                "start_time": now.isoformat(),
                "end_time": (now + timedelta(hours=1)).isoformat(),
                "dynamic_requests": [{"template_id": template}] * 3,
            },
        ).json()["id"]
        cleanup.reservation_ids.append(rid)
        _open_dialog(page, purpose)
        notice = page.get_by_test_id("provisioning-notice")
        for count in (1, 2):
            expect(notice).to_contain_text(f"{count} of 3 instances made.", timeout=60_000)
        expect(notice).to_contain_text("The reservation starts when all of them are made.")
        dialog = page.locator("dialog[open]")
        expect(dialog.get_by_text("ACTIVE", exact=True)).to_be_visible(timeout=60_000)
        expect(notice).to_have_count(0, timeout=WAIT_MS)
    finally:
        try:
            cleanup.close()
        finally:
            # A template is deleted once its instances are destroyed.
            _wait_until(
                lambda: not [path for path in reversed(made) if api.delete(path)],
                "the template's objects were not deleted",
            )
