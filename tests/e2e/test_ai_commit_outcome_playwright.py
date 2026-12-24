"""Playwright e2e test: an AI commit whose answer is lost is not told as one that failed
(issue #2321, AI-UI-24).

The browser sends a real commit, the test lets the stack answer it, and then drops the
answer. The topology and the reservation exist by then, so a dialog that said the commit
failed would send the person to commit again. The dialog says that the outcome is not known
and names both places to look, in itself, since an open dialog covers the toasts. Once it is
closed the toast says the same, longer than the four seconds of an ordinary one, until it is
dismissed. Both places hold what the commit made.

On the AI mock stack the proposal is the mock's: one device of the first template, in sorted
order, that shows a device available over the window. It needs a seeded stack, as
tests/e2e/test_ai_generate_window_playwright.py does; with no AI provider it skips.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import pytest
from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, pw_api, pw_login, pw_token
from .editor_checks import wait_canvas_ready
from .editor_lab import Cleanup, StackApi
from .test_ai_generate_window_playwright import _LOCAL_INPUT_JS

pytestmark = pytest.mark.timeout(180)

WAIT_MS = 30_000
COMMIT_ROUTE = re.compile(r".*/api/ai/commit$")
# How long react-hot-toast shows an error by default, and some more.
PAST_AN_ORDINARY_TOAST_MS = 6_000


@pytest.mark.seeded_skip_ok(
    "skips only on a stack with no AI provider; the gate, CI, and nightly stacks run "
    "the AI mock (issue #1408)"
)
def test_a_commit_whose_answer_is_lost_says_where_to_look_until_dismissed(pw_page):
    page = pw_page
    pw_login(page)
    status = pw_api(page, "GET", "/ai/status", allow_errors=True)
    if status.status_code != 200 or not status.json().get("enabled"):
        pytest.skip("AI feature gate disabled; nothing to test here")
    token = pw_token(page)
    assert token, "no access token in localStorage after the sign-in"
    cleanup = Cleanup(StackApi(token))
    stamp = datetime.now().strftime("%H%M%S%f")
    name = f"e2e-ai-lost-{stamp}"

    def made() -> list[str]:
        """The topologies of the commit's name, each noted for the cleanup with what holds it."""
        listed = pw_api(page, "GET", f"/cabling/topologies?search={name}").json()["items"]
        booked = pw_api(page, "GET", "/reservations/?limit=500").json()["items"]
        for topology in listed:
            if topology["id"] not in cleanup.topology_ids:
                cleanup.topology_ids.append(topology["id"])
                cleanup.reservation_ids += [
                    r["id"] for r in booked if r["topology_id"] == topology["id"]
                ]
        return [topology["id"] for topology in listed]

    try:
        editor_id = cleanup.topology(f"e2e-ai-lost-editor-{stamp}")
        start = (datetime.now(timezone.utc) + timedelta(days=4)).replace(second=0, microsecond=0)
        page.goto(f"{HOST_BASE_URL}/topology/{editor_id}")
        wait_canvas_ready(page)
        page.get_by_role("button", name="Use AI", exact=True).click()
        dialog = page.locator("dialog[open]")
        dialog.locator("#ai-prompt").fill("one device for the window")
        for field, instant in (("#ai-start", start), ("#ai-end", start + timedelta(hours=1))):
            dialog.locator(field).fill(page.evaluate(_LOCAL_INPUT_JS, instant.isoformat()))
        dialog.get_by_role("button", name="Generate", exact=True).click()
        page.get_by_role("button", name="Accept", exact=True).click(timeout=WAIT_MS)
        dialog = page.locator("dialog[open]")
        expect(dialog).to_have_accessible_name("Commit AI proposal", timeout=WAIT_MS)
        dialog.locator("#ai-commit-name").fill(name)

        answered: list[tuple[int, str]] = []

        def lose_the_answer(route) -> None:
            answer = route.fetch()
            answered.append((answer.status, answer.text()))
            route.abort("connectionreset")

        page.route(COMMIT_ROUTE, lose_the_answer)
        dialog.get_by_role("button", name="Commit", exact=True).click()

        said = dialog.get_by_role("alert")
        expect(said).to_contain_text("No usable answer came back", timeout=WAIT_MS)
        assert [code for code, _text in answered] == [200], answered
        expect(said).to_contain_text("look on the Reservations page")
        expect(said).to_contain_text("on the Topologies page")
        expect(said).to_contain_text(name)
        expect(page.get_by_text("Commit failed")).to_have_count(0)
        # The dialog keeps what was typed.
        expect(dialog.locator("#ai-commit-name")).to_have_value(name)

        # Both places hold what the commit made.
        [topology_id] = made()
        assert len(cleanup.reservation_ids) == 1, topology_id

        # The toast is there once the dialog is closed, and waits for the person.
        page.wait_for_timeout(PAST_AN_ORDINARY_TOAST_MS)
        dialog.get_by_role("button", name="Cancel", exact=True).click()
        toast = page.get_by_role("status").filter(has_text="No usable answer came back")
        expect(toast).to_be_visible()
        expect(toast).to_contain_text(name)
        toast.get_by_role("button", name="Dismiss", exact=True).click()
        expect(toast).to_have_count(0, timeout=WAIT_MS)
        page.goto(f"{HOST_BASE_URL}/topologies")
        page.get_by_placeholder(re.compile("search", re.IGNORECASE)).first.fill(name)
        expect(page.get_by_text(name, exact=True).first).to_be_visible(timeout=WAIT_MS)
    finally:
        page.unroute(COMMIT_ROUTE)
        made()
        cleanup.close()
