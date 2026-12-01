"""Playwright e2e: the topology editor asks before unsaved edits are thrown away (issue #1342).

A topology is created through the API with no canvas, opened in the editor, and
edited from the equipment browser's "Add to canvas" button for a network
element (a device-free item, so the test needs no seeded inventory and never
skips). Then:

- a click on the header's Reservations link opens the "Leave without saving?"
  confirm (a native dialog named by its title), the URL stays on the editor,
  and "Keep editing" closes it with the added node still on the canvas;
- the same click again, answered with "Leave", reaches /reservations, and the
  API read-back shows the stored canvas never received the edit;
- while the canvas holds an unsaved edit, closing the page with its
  `beforeunload` handlers run raises a `beforeunload` dialog, and dismissing
  it keeps the page open; after Save the same close raises none;
- a Save whose PUT is held in flight (`page.route`), then a click on the
  Reservations link: the question opens, and once the PUT is released and the
  canvas reads clean the page goes to /reservations on its own, with the
  question closed (issue #1660).

The wording is hand-mirrored from `frontend/src/lib/unsavedChanges.ts`. The
topology is created and removed through `tests/e2e/editor_lab.py`'s `Cleanup`
(the checked delete of the teardown contract), with a token read once after
sign-in, so the cleanup works after the page has closed.
Playwright accepts a `beforeunload` dialog on its own only when no `dialog`
listener is registered; the test registers one, so it answers each itself.
"""

import time

from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, pw_login, pw_token
from .editor_checks import wait_canvas_ready
from .editor_lab import Cleanup, StackApi

WAIT_MS = 15_000
QUESTION = "Leave without saving?"
ELEMENT_LABEL = "VLAN segment"
# A cancelable `beforeunload` dispatched in the page: the guard's listener,
# registered in an effect after the render that made the canvas dirty (or
# removed in one after the render that made it clean), cancels it exactly
# while the canvas is unsaved.
GUARD_ARMED_JS = (
    "() => { const e = new Event('beforeunload', {cancelable: true}); "
    "window.dispatchEvent(e); return e.defaultPrevented; }"
)
GUARD_DISARMED_JS = (
    "() => { const e = new Event('beforeunload', {cancelable: true}); "
    "window.dispatchEvent(e); return !e.defaultPrevented; }"
)


def _stored_node_count(api: StackApi, topology_id: str) -> int:
    topology = api.call("GET", f"/cabling/topologies/{topology_id}").json()
    return len((topology.get("canvas_data") or {}).get("nodes", []))


def _signed_in_cleanup(page) -> Cleanup:
    pw_login(page)
    token = pw_token(page)
    assert token, "no access token in localStorage after the sign-in"
    return Cleanup(StackApi(token))


def _open_with_one_edit(page, topology_id: str):
    """Open the editor on the topology and add one network element node."""
    page.goto(f"{HOST_BASE_URL}/topology/{topology_id}")
    wait_canvas_ready(page)
    nodes = page.locator(".react-flow__node")
    expect(nodes).to_have_count(0)
    page.get_by_role("button", name=f"Add to canvas: {ELEMENT_LABEL}", exact=True).click()
    expect(nodes).to_have_count(1, timeout=WAIT_MS)
    return nodes


def _reservations_link(page):
    return page.locator("nav[aria-label='Main']").get_by_role(
        "link", name="Reservations", exact=True
    )


def test_a_nav_link_asks_first_and_keep_editing_keeps_the_edit(pw_page):
    cleanup = _signed_in_cleanup(pw_page)
    try:
        topology_id = cleanup.topology(f"e2e-pw-unsaved-{int(time.time() * 1000)}")
        nodes = _open_with_one_edit(pw_page, topology_id)
        editor_url = f"{HOST_BASE_URL}/topology/{topology_id}"

        _reservations_link(pw_page).click()
        dialog = pw_page.locator("dialog[open]")
        expect(dialog).to_have_accessible_name(QUESTION, timeout=WAIT_MS)
        expect(dialog).to_contain_text(
            "This topology has changes that are not saved. If you leave, they are lost."
        )
        assert pw_page.url == editor_url, pw_page.url

        dialog.get_by_role("button", name="Keep editing", exact=True).click()
        expect(pw_page.locator("dialog[open]")).to_have_count(0, timeout=WAIT_MS)
        assert pw_page.url == editor_url, pw_page.url
        expect(nodes).to_have_count(1)

        # Asked again, then left: the edit is dropped, never stored.
        _reservations_link(pw_page).click()
        dialog = pw_page.locator("dialog[open]")
        expect(dialog).to_have_accessible_name(QUESTION, timeout=WAIT_MS)
        dialog.get_by_role("button", name="Leave", exact=True).click()
        pw_page.wait_for_url(f"{HOST_BASE_URL}/reservations", timeout=WAIT_MS)
        expect(pw_page.locator("dialog[open]")).to_have_count(0)
        assert _stored_node_count(cleanup.api, topology_id) == 0
    finally:
        cleanup.close()


def test_closing_the_page_with_an_unsaved_edit_asks_and_after_save_does_not(pw_page):
    cleanup = _signed_in_cleanup(pw_page)
    seen: list[str] = []

    def dismiss(dialog):
        seen.append(dialog.type)
        dialog.dismiss()

    try:
        topology_id = cleanup.topology(f"e2e-pw-unsaved-close-{int(time.time() * 1000)}")
        _open_with_one_edit(pw_page, topology_id)
        # The node is drawn before the guard's effect has run; wait for it.
        pw_page.wait_for_function(GUARD_ARMED_JS, timeout=WAIT_MS)
        pw_page.on("dialog", dismiss)
        pw_page.close(run_before_unload=True)
        # The dismissed prompt keeps the page; wait for the browser to ask.
        deadline = time.monotonic() + WAIT_MS / 1000
        while not seen and time.monotonic() < deadline:
            pw_page.wait_for_timeout(100)
        assert seen == ["beforeunload"], seen
        assert not pw_page.is_closed()

        # Saved, the page is clean: the same close raises no prompt.
        with pw_page.expect_response(
            lambda r: (
                r.request.method == "PUT"
                and r.url.endswith(f"/api/cabling/topologies/{topology_id}")
            )
        ) as put:
            pw_page.get_by_role("button", name="Save", exact=True).click()
        assert put.value.status == 200, put.value.status
        assert _stored_node_count(cleanup.api, topology_id) == 1
        expect(pw_page.get_by_text("Topology saved", exact=True)).to_be_visible(timeout=WAIT_MS)
        seen.clear()
        # The toast can show before the render that reads the canvas clean has
        # removed the listener; wait for it.
        pw_page.wait_for_function(GUARD_DISARMED_JS, timeout=WAIT_MS)
        with pw_page.expect_event("close", timeout=WAIT_MS):
            pw_page.close(run_before_unload=True)
        assert seen == [], seen
    finally:
        cleanup.close()


def test_a_nav_click_while_a_save_is_in_flight_goes_once_the_save_lands(pw_page):
    cleanup = _signed_in_cleanup(pw_page)
    held: list = []
    put_glob = ""

    def hold_put(route):
        if route.request.method == "PUT":
            held.append(route)
        else:
            route.continue_()

    try:
        topology_id = cleanup.topology(f"e2e-pw-unsaved-inflight-{int(time.time() * 1000)}")
        _open_with_one_edit(pw_page, topology_id)
        editor_url = f"{HOST_BASE_URL}/topology/{topology_id}"
        put_glob = f"**/api/cabling/topologies/{topology_id}"
        pw_page.route(put_glob, hold_put)

        pw_page.get_by_role("button", name="Save", exact=True).click()
        # The click sends the PUT through the app's request chain; wait for it
        # to reach the handler rather than assume it already has.
        deadline = time.monotonic() + WAIT_MS / 1000
        while not held and time.monotonic() < deadline:
            pw_page.wait_for_timeout(100)
        assert len(held) == 1, held

        _reservations_link(pw_page).click()
        dialog = pw_page.locator("dialog[open]")
        expect(dialog).to_have_accessible_name(QUESTION, timeout=WAIT_MS)
        assert pw_page.url == editor_url, pw_page.url

        held[0].continue_()
        pw_page.wait_for_url(f"{HOST_BASE_URL}/reservations", timeout=WAIT_MS)
        expect(pw_page.locator("dialog[open]")).to_have_count(0, timeout=WAIT_MS)
        assert _stored_node_count(cleanup.api, topology_id) == 1
    finally:
        if put_glob:
            pw_page.unroute(put_glob, hold_put)
        cleanup.close()
