"""Playwright e2e test: the AI dialogs carry the booking window (issue #1948).

The generate dialog sends a start and an end time with the prompt; the planner
offers only devices free for that whole window (AI-GEN-18, AI-RESOLVE-16) and echoes
the window (AI-GEN-20); the commit dialog starts from that window and, once a time
is changed, says the devices were chosen for the earlier one, and a cancelled change
is gone on the next opening (AI-UI-21). Before that, a window longer than the cap
`GET /ai/status` reports is refused in the dialog with the service's sentence and
nothing is sent (AI-GEN-1).

On the AI mock stack the proposal is the mock's: one device of the first template,
in sorted order, that shows a device available over the window. The test does not
depend on which; it reads the generate answer the page received, then asks
`POST /reservations/availability` through the API that the proposed device is free
over the echoed window, the planner's invariant read back. It runs on a seeded stack
(at least one template with a device free three days from now); with no AI provider
it skips. Nothing is booked: the commit dialog is cancelled and the proposal
rejected, and the empty topology is deleted through the checked helper.

Times are typed and compared in the browser's own zone (the issue #1100 trap): the
datetime-local values and their instants are computed in the page, never on the host.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, pw_api, pw_login, pw_token
from .editor_checks import wait_canvas_ready
from .editor_lab import Cleanup, StackApi

pytestmark = pytest.mark.timeout(180)

WAIT_MS = 30_000

_LOCAL_INPUT_JS = """(iso) => {
  const d = new Date(iso);
  const pad = (n) => String(n).padStart(2, '0');
  return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()) +
    'T' + pad(d.getHours()) + ':' + pad(d.getMinutes());
}"""
_TO_INSTANT_JS = "(v) => new Date(v).toISOString()"

CHANGED_NOTE = (
    "Devices were chosen for the earlier window; the new window is checked when you commit."
)


@pytest.mark.seeded_skip_ok(
    "skips only on a stack with no AI provider; the gate, CI, and nightly stacks run "
    "the AI mock (issue #1408)"
)
def test_the_generate_window_reaches_the_planner_and_the_commit_dialog(pw_page):
    page = pw_page
    pw_login(page)
    status = pw_api(page, "GET", "/ai/status", allow_errors=True)
    if status.status_code != 200 or not status.json().get("enabled"):
        pytest.skip("AI feature gate disabled; nothing to test here")
    token = pw_token(page)
    assert token, "no access token in localStorage after the sign-in"
    cleanup = Cleanup(StackApi(token))
    try:
        topology_id = cleanup.topology(f"e2e-ai-window-{datetime.now().strftime('%H%M%S%f')}")
        start = (datetime.now(timezone.utc) + timedelta(days=3)).replace(second=0, microsecond=0)
        start_local = page.evaluate(_LOCAL_INPUT_JS, start.isoformat())
        end_local = page.evaluate(_LOCAL_INPUT_JS, (start + timedelta(hours=4)).isoformat())

        page.goto(f"{HOST_BASE_URL}/topology/{topology_id}")
        wait_canvas_ready(page)
        page.get_by_role("button", name="Use AI", exact=True).click()
        dialog = page.locator("dialog[open]")
        expect(dialog).to_have_accessible_name("Generate topology with AI", timeout=WAIT_MS)
        dialog.locator("#ai-prompt").fill("one device for the window")
        dialog.locator("#ai-start").fill(start_local)
        cap = (status.json().get("generation_window") or {}).get("max_duration_seconds") or 0
        if cap:
            sent: list[str] = []
            page.on(
                "request",
                lambda r: sent.append(r.url) if r.url.endswith("/api/ai/generate") else None,
            )
            too_long = start + timedelta(seconds=cap + 60)
            dialog.locator("#ai-end").fill(page.evaluate(_LOCAL_INPUT_JS, too_long.isoformat()))
            dialog.get_by_role("button", name="Generate", exact=True).click()
            expect(
                page.get_by_text(f"reservation duration exceeds the maximum of {cap}s", exact=True)
            ).to_be_visible(timeout=WAIT_MS)
            assert sent == []
        dialog.locator("#ai-end").fill(end_local)
        with page.expect_response(
            lambda r: r.url.endswith("/api/ai/generate") and r.request.method == "POST",
            timeout=WAIT_MS,
        ) as answer:
            dialog.get_by_role("button", name="Generate", exact=True).click()
        assert answer.value.status == 200, answer.value.text()
        proposal = answer.value.json()
        expected_window = {
            "start_time": page.evaluate(_TO_INSTANT_JS, start_local),
            "end_time": page.evaluate(_TO_INSTANT_JS, end_local),
        }
        echoed = {
            key: page.evaluate(_TO_INSTANT_JS, value) for key, value in proposal["window"].items()
        }
        assert echoed == expected_window, (proposal["window"], expected_window)

        # The planner's invariant, read back: every proposed device is free over the window.
        device_ids = [d["device"]["id"] for d in proposal["devices"]]
        assert device_ids, proposal
        verdict = pw_api(
            page,
            "POST",
            "/reservations/availability",
            json={"device_ids": device_ids, **proposal["window"]},
        ).json()
        assert all(entry["free"] for entry in verdict["devices"]), verdict

        # The commit dialog starts from the window and notes a change.
        page.get_by_role("button", name="Accept", exact=True).click()
        commit = page.locator("dialog[open]")
        expect(commit).to_have_accessible_name("Commit AI proposal", timeout=WAIT_MS)
        expect(commit.locator("#ai-commit-start")).to_have_value(start_local)
        expect(commit.locator("#ai-commit-end")).to_have_value(end_local)
        expect(commit.get_by_text(CHANGED_NOTE, exact=True)).to_have_count(0)
        later_end = page.evaluate(_LOCAL_INPUT_JS, (start + timedelta(hours=6)).isoformat())
        commit.locator("#ai-commit-end").fill(later_end)
        expect(commit.get_by_text(CHANGED_NOTE, exact=True)).to_be_visible()
        commit.locator("#ai-commit-end").fill(end_local)
        expect(commit.get_by_text(CHANGED_NOTE, exact=True)).to_have_count(0)

        # A change left behind by Cancel is gone on the next opening.
        commit.locator("#ai-commit-end").fill(later_end)
        expect(commit.get_by_text(CHANGED_NOTE, exact=True)).to_be_visible()
        commit.get_by_role("button", name="Cancel", exact=True).click()
        expect(page.locator("dialog[open]")).to_have_count(0, timeout=WAIT_MS)
        page.get_by_role("button", name="Accept", exact=True).click()
        commit = page.locator("dialog[open]")
        expect(commit).to_have_accessible_name("Commit AI proposal", timeout=WAIT_MS)
        expect(commit.locator("#ai-commit-end")).to_have_value(end_local)
        expect(commit.get_by_text(CHANGED_NOTE, exact=True)).to_have_count(0)
        commit.get_by_role("button", name="Cancel", exact=True).click()
        expect(page.locator("dialog[open]")).to_have_count(0, timeout=WAIT_MS)
        page.get_by_role("button", name="Reject", exact=True).click()
    finally:
        cleanup.close()
