"""Playwright e2e: Edit Resources while cabling is stopped (RES-FORK-27).

Self-seeds through the API (`editor_lab.Lab`): an ACTIVE reservation of two fresh devices,
with no topology. In the dialog device B is taken off and saved while cabling is stopped.
The toast says that the reservation was not changed and to try again, the dialog stays open
with the choice in it, and the API reads both devices. Cabling is started, the same dialog
is saved again, and the reservation holds device A alone.

It stops and starts the stack's own cabling service with docker compose, as
`tests/integration/test_ai_commit_outcomes_live.py` does.
"""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, pw_login, pw_token
from .editor_lab import Cleanup, Lab, StackApi

pytestmark = pytest.mark.timeout(300)

REPO_ROOT = Path(__file__).resolve().parents[2]
WAIT_MS = 30_000


def _compose(*args: str) -> None:
    """COMPOSE_PROJECT_NAME of the environment picks the stack."""
    done = subprocess.run(
        ["docker", "compose", *args], cwd=REPO_ROOT, capture_output=True, text=True, timeout=120
    )
    assert done.returncode == 0, done.stderr


def _until_cabling_answers(api: StackApi) -> None:
    deadline = time.monotonic() + 120
    while True:
        try:
            api.call("GET", "/cabling/topologies")
            return
        except (AssertionError, httpx.HTTPError):
            assert time.monotonic() < deadline, "cabling did not come back"
            time.sleep(1)


def test_a_removal_while_cabling_is_down_says_nothing_was_changed_and_can_be_saved_again(pw_page):
    page = pw_page
    pw_login(page)
    token = pw_token(page)
    assert token, "no access token in localStorage after the sign-in"
    api = StackApi(token)
    lab = Lab(api, "cabling-down")
    cleanup = Cleanup(api)
    stopped = False
    try:
        lab.build(cables=0)
        purpose = lab.name("res")
        rid = cleanup.reservation([lab.a.id, lab.b.id], None, purpose)
        assert lab.wait_active(rid) == "ACTIVE"

        def booked() -> set[str]:
            return set(api.call("GET", f"/reservations/{rid}").json()["device_ids"])

        page.goto(f"{HOST_BASE_URL}/reservations")
        page.get_by_role(
            "button", name=f"{rid[:8]}, open reservation: {purpose}", exact=True
        ).click()
        detail = page.locator("dialog[open]")
        expect(detail).to_have_accessible_name("Reservation", timeout=WAIT_MS)
        detail.get_by_role("button", name="Edit Resources", exact=True).click()
        dialog = page.locator("dialog[open]").filter(has_text="Edit Reservation Devices")
        remove = dialog.get_by_role("button", name="Remove", exact=True)
        # A selected device's row is its name and its own Remove button.
        of_b = remove.locator("xpath=..").filter(has_text=lab.b.name).get_by_role("button")
        expect(of_b).to_be_visible(timeout=WAIT_MS)
        of_b.click()
        expect(dialog.get_by_text("Selected Devices (1)", exact=True)).to_be_visible()
        save = dialog.get_by_role("button", name="Save Changes", exact=True)

        def saved():
            return page.expect_response(
                lambda r: r.request.method == "PATCH" and r.url.endswith(f"/reservations/{rid}"),
                timeout=WAIT_MS,
            )

        stopped = True
        _compose("stop", "-t", "5", "cabling")
        with saved() as refused:
            save.click()
        assert refused.value.status == 503, refused.value.text()
        toast = page.get_by_text("The reservation was not changed. Try again in a minute.")
        expect(toast).to_be_visible(timeout=WAIT_MS)
        expect(dialog.get_by_text("Selected Devices (1)", exact=True)).to_be_visible()
        assert booked() == {lab.a.id, lab.b.id}

        _compose("start", "cabling")
        _until_cabling_answers(api)
        stopped = False
        expect(save).to_be_enabled(timeout=WAIT_MS)
        with saved() as made:
            save.click()
        assert made.value.status == 200, made.value.text()
        expect(dialog).to_have_count(0, timeout=WAIT_MS)
        assert booked() == {lab.a.id}
        assert api.call("GET", f"/inventory/devices/{lab.b.id}").json()["status"] == "AVAILABLE"
    finally:
        try:
            if stopped:
                _compose("start", "cabling")
                _until_cabling_answers(api)
        finally:
            try:
                cleanup.close()
            finally:
                lab.teardown()
