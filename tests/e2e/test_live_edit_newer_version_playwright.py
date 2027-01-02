"""Playwright e2e: a Commit from an editor opened earlier never releases what another editor
committed since without saying so (issue #2387, TOPO-UIFORK-20).

Two browsers, each signed in on its own, open live edit on one reservation of two devices
that no line joins yet. The first draws a line and commits it. The second, which still shows
the version before it, draws a line of its own and presses Commit. Nothing is stored, and a
dialog names the first one's line as what Overwrite would release.

- `Reload` puts the first one's version on the canvas, and a Commit of it releases nothing.
- `Overwrite` releases that line and wires the second one's. The first browser is told in
  its turn when it commits again.
- `Keep editing` keeps the drawing, and a reload of the page does not get around the question,
  since the draft says which version it was made from.

The last test is the other direction: one editor that commits, edits, commits, leaves, comes
back, restores an older version, and commits is never asked.

Everything is done by pointer and by button; the API only seeds (`editor_lab.Lab`) and reads
what is stored.
"""

from __future__ import annotations

import re

import pytest
from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, pw_login, pw_token, pw_tracked_page
from .editor_checks import pointer_target, wait_canvas_ready
from .editor_lab import Cleanup, Lab, StackApi, device_node
from .test_live_edit_removal_playwright import _commit
from .test_smoke_editor_playwright import _draw_line
from .test_version_view_writes_playwright import _is_draft_put, _leave_and_come_back, _version_row

pytestmark = pytest.mark.timeout(240)

WAIT_MS = 30_000
TITLE = "A newer version was committed"


@pytest.fixture
def lab(pw_page):
    pw_login(pw_page)
    token = pw_token(pw_page)
    assert token, "no access token in localStorage after the sign-in"
    lab = Lab(StackApi(token), "newerversion")
    try:
        yield lab.build(cables=2)
    finally:
        lab.teardown()


@pytest.fixture
def editor(lab):
    """The address of live edit on an ACTIVE reservation of both devices, and its id."""
    cleanup = Cleanup(lab.api)
    try:
        topology_id = cleanup.topology(
            lab.name("topo"),
            {
                "nodes": [device_node("n-a", lab.a, 100, 300), device_node("n-b", lab.b, 560, 300)],
                "edges": [],
            },
        )
        rid = cleanup.reservation([lab.a.id, lab.b.id], topology_id, lab.name("res"))
        assert lab.wait_active(rid) == "ACTIVE"
        yield f"{HOST_BASE_URL}/topology/{topology_id}?reservationId={rid}", rid
    finally:
        cleanup.close()


@pytest.fixture
def second_browser(pw_browser):
    """Another person's browser: a context of its own, signed in on its own."""
    context = pw_browser.new_context(ignore_https_errors=True)
    try:
        with pw_tracked_page(context) as page:
            pw_login(page)
            yield page
    finally:
        context.close()


def _open(page, url: str, lines: int = 0) -> None:
    page.goto(url)
    wait_canvas_ready(page)
    expect(page.locator(".react-flow__node")).to_have_count(2, timeout=WAIT_MS)
    expect(page.locator(".react-flow__edge")).to_have_count(lines, timeout=WAIT_MS)
    expect(page.get_by_role("button", name="Commit to reservation", exact=True)).to_be_enabled(
        timeout=WAIT_MS
    )


def _wire(page, lab: Lab, number: int) -> None:
    """Draws the line of the lab's cable `number` between the two devices."""
    _draw_line(page, "n-a", "right", "n-b", "left")
    dialog = page.locator("dialog[open]")
    for port in (lab.a.ports[number], lab.b.ports[number]):
        row = dialog.locator(f'[data-testid="port-row-{port["id"]}"]')
        expect(row).to_have_attribute("tabindex", "0", timeout=WAIT_MS)
        row.click()
    dialog.get_by_role("button", name="Add 1 connection", exact=True).click()
    expect(page.locator("dialog[open]")).to_have_count(0, timeout=WAIT_MS)


def _wired(lab: Lab, rid: str) -> set[str]:
    """The ports of the first device that the reservation's fork wires now."""
    fork = lab.api.call("GET", f"/reservations/{rid}/fork").json()
    return {
        c["port_a"] if c["device_a_id"] == lab.a.id else c["port_b"] for c in fork["connections"]
    }


def _line_text(lab: Lab, number: int) -> re.Pattern:
    """The list's words for a line, whichever of its ends comes first. A name sits between
    the two marks that keep it from changing the text around it, or in a `<bdi>`."""
    a = f"{re.escape(lab.a.name)} {re.escape(lab.a.ports[number]['name'])}"
    b = f"{re.escape(lab.b.name)} {re.escape(lab.b.ports[number]['name'])}"
    return re.compile(f"^Line ({a} to {b}|{b} to {a})$")


def _commit_refused(page, rid: str):
    """Presses Commit, which is refused, and returns the dialog that says so."""
    with page.expect_response(
        lambda r: r.request.method == "POST" and r.url.endswith(f"{rid}/fork/save"),
        timeout=WAIT_MS,
    ) as saved:
        page.get_by_role("button", name="Commit to reservation", exact=True).click()
    assert saved.value.status == 409, saved.value.text()
    dialog = page.locator("dialog[open]")
    expect(dialog).to_have_accessible_name(TITLE, timeout=WAIT_MS)
    return dialog


def _second_is_refused(first, second, url: str, lab: Lab, rid: str):
    """Both open version 1; the first commits cable 0 and the second is refused for it."""
    _open(first, url)
    _open(second, url)
    _wire(first, lab, 0)
    assert _commit(first, rid) == (2, [])
    _wire(second, lab, 1)
    dialog = _commit_refused(second, rid)
    expect(dialog.get_by_role("listitem")).to_have_text([_line_text(lab, 0)], timeout=WAIT_MS)
    assert _wired(lab, rid) == {lab.a.ports[0]["name"]}
    return dialog


def test_reload_takes_the_newer_version_and_releases_nothing(pw_page, second_browser, lab, editor):
    url, rid = editor
    dialog = _second_is_refused(pw_page, second_browser, url, lab, rid)
    dialog.get_by_role("button", name="Reload", exact=True).click()
    expect(second_browser.locator("dialog[open]")).to_have_count(0, timeout=WAIT_MS)
    label = f"{lab.a.ports[0]['name']} to {lab.b.ports[0]['name']}"
    expect(second_browser.get_by_text(label, exact=True)).to_be_visible(timeout=WAIT_MS)
    expect(second_browser.locator(".react-flow__edge")).to_have_count(1)
    assert _commit(second_browser, rid) == (3, [])
    assert _wired(lab, rid) == {lab.a.ports[0]["name"]}


def test_overwrite_releases_what_it_listed_and_the_first_is_told_in_its_turn(
    pw_page, second_browser, lab, editor
):
    url, rid = editor
    dialog = _second_is_refused(pw_page, second_browser, url, lab, rid)
    with second_browser.expect_response(
        lambda r: r.request.method == "POST" and r.url.endswith(f"{rid}/fork/save"),
        timeout=WAIT_MS,
    ) as saved:
        dialog.get_by_role("button", name="Overwrite", exact=True).click()
    assert saved.value.status == 200, saved.value.text()
    expect(second_browser.locator("dialog[open]")).to_have_count(0, timeout=WAIT_MS)
    assert _wired(lab, rid) == {lab.a.ports[1]["name"]}

    told = _commit_refused(pw_page, rid)
    expect(told.get_by_role("listitem")).to_have_text([_line_text(lab, 1)], timeout=WAIT_MS)
    assert _wired(lab, rid) == {lab.a.ports[1]["name"]}


def test_keep_editing_and_a_reload_of_the_page_do_not_get_around_the_question(
    pw_page, second_browser, lab, editor
):
    url, rid = editor
    dialog = _second_is_refused(pw_page, second_browser, url, lab, rid)
    # From the keyboard: the focus is inside the dialog, and Escape keeps the drawing.
    dialog.get_by_role("button", name="Keep editing", exact=True).focus()
    second_browser.keyboard.press("Escape")
    expect(second_browser.locator("dialog[open]")).to_have_count(0, timeout=WAIT_MS)
    expect(second_browser.locator(".react-flow__edge")).to_have_count(1)
    expect(second_browser.get_by_text("Draft saved", exact=True)).to_be_visible(timeout=WAIT_MS)
    _open(second_browser, url, lines=1)
    dialog = _commit_refused(second_browser, rid)
    expect(dialog.get_by_role("listitem")).to_have_text([_line_text(lab, 0)], timeout=WAIT_MS)
    assert _wired(lab, rid) == {lab.a.ports[0]["name"]}


def test_a_lone_editor_is_never_asked(pw_page, lab, editor):
    url, rid = editor
    page = pw_page
    _open(page, url)
    _wire(page, lab, 0)
    assert _commit(page, rid) == (2, [])

    # An edit right after, left as a draft, and committed in a later visit of the same tab.
    _wire(page, lab, 1)
    _leave_and_come_back(page)
    assert _commit(page, rid) == (3, [])
    assert _wired(lab, rid) == {lab.a.ports[0]["name"], lab.a.ports[1]["name"]}

    # A draft sent, and the page loaded again before the Commit.
    node_b = page.locator('.react-flow__node[data-id="n-b"]')
    page.mouse.click(*pointer_target(node_b))
    with page.expect_response(_is_draft_put, timeout=WAIT_MS) as stored:
        page.keyboard.press("ArrowDown")
    assert stored.value.status == 200, stored.value.text()
    page.reload()
    wait_canvas_ready(page)
    assert _commit(page, rid) == (4, [])

    # Back to the version with one line, with a reload before that Commit too.
    page.get_by_role("button", name="History", exact=True).click()
    _version_row(page, 2).get_by_role("button", name="Restore", exact=True).click()
    page.locator("dialog[open]").get_by_role("button", name="Restore", exact=True).click()
    expect(page.get_by_text("Draft replaced with the restored version.")).to_be_visible(
        timeout=WAIT_MS
    )
    page.reload()
    wait_canvas_ready(page)
    assert _commit(page, rid) == (5, [])
    assert _wired(lab, rid) == {lab.a.ports[0]["name"]}
