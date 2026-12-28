"""Playwright e2e: in live edit the newest canvas of the page stays stored, whatever order
its writes reach the server in (issues #2425 and #2426; TOPO-ORDER-1, TOPO-UIFORK-18,
TOPO-UIFORK-19).

- The Commit's request is held and the page is answered 503. The page says that the Commit
  may still be stored. A device is moved and its draft is stored. Then the held request
  reaches the server: it is refused, the moved device is still stored, and the reservation
  has no new version.
- The same after an edit that is undone: the canvas on screen is the stored draft again, and
  it is sent, so the Commit's canvas is refused when it reaches the server.
- Two drafts are out and their edits are undone. The newer one is stored, and the answer to
  the older one comes first: the bar does not say `Draft saved` until the canvas on screen is
  sent and stored.
- A draft is held in the browser, the device is moved again, and Commit is pressed. After
  the Commit the page is left, and the held draft goes on: it is refused, and the stored
  canvas is the one the Commit carried.

Every step waits on its own request or answer, and what is stored is read back through the
API. The tests create what they need (`editor_lab.py`) and take it down with its checked
helpers.
"""

from __future__ import annotations

import re

import pytest
from playwright.sync_api import expect

from .conftest import pw_api, pw_login, pw_token
from .editor_lab import Cleanup, Lab, StackApi, device_node
from .test_live_edit_commit_holds_canvas_playwright import (
    PAST_THE_AUTOSAVE_MS,
    WAIT_MS,
    _box,
    _grab,
    _Held,
    _is_draft_put,
    _leave,
    _open_live_edit,
    _placed,
    _stored,
)

pytestmark = pytest.mark.timeout(240)

MAY_BE_STORED = (
    "No usable answer came back, so this Commit may still be stored. Your canvas is unchanged. "
    "Commit again to make sure it is stored."
)


@pytest.fixture
def lab(pw_page):
    """Sign in, then two fresh palette devices, torn down after the test."""
    pw_login(pw_page)
    token = pw_token(pw_page)
    assert token, "no access token in localStorage after the sign-in"
    lab = Lab(StackApi(token), "newestcanvas")
    try:
        yield lab.build(cables=0)
    finally:
        lab.teardown()


@pytest.fixture
def cleanup(lab):
    """Reservations and topologies, removed before the lab's devices are."""
    cleanup = Cleanup(lab.api)
    try:
        yield cleanup
    finally:
        cleanup.close()


def _drag(page, dx: int, dy: int) -> None:
    before = _box(page, "n-own")
    x, y = _grab(page, "n-own")
    page.mouse.move(x + dx, y + dy, steps=8)
    page.mouse.up()
    assert _box(page, "n-own") != before, "the drag moved nothing"


def _versions(lab, rid: str) -> list[int]:
    fork = lab.api.call("GET", f"/reservations/{rid}/fork").json()
    return [version["version_number"] for version in fork["versions"]]


def test_a_commit_stored_late_does_not_replace_the_draft_made_since(pw_page, lab, cleanup):
    page = pw_page
    rid, commit, _ = _open_live_edit(page, lab, cleanup, [device_node("n-own", lab.a, 0, 0)])
    versions = _versions(lab, rid)
    save_url = re.compile(rf".*/api/reservations/{rid}/fork/save$")
    held: list[dict] = []

    def answer_503(route) -> None:
        held.append(route.request.post_data_json)
        detail = "Failed to contact cabling service: ReadTimeout"
        route.fulfill(status=503, json={"detail": detail})

    page.route(save_url, answer_503)
    with page.expect_response(save_url, timeout=WAIT_MS) as answered:
        commit.click()
    assert answered.value.status == 503
    expect(page.get_by_text(MAY_BE_STORED, exact=True)).to_be_visible(timeout=WAIT_MS)
    expect(commit).to_be_enabled(timeout=WAIT_MS)
    with page.expect_response(lambda r: _is_draft_put(r.request), timeout=WAIT_MS) as put:
        _drag(page, 90, 70)
    assert put.value.status == 200, put.value.text()
    moved = _placed(_stored(lab, rid))
    assert moved["n-own"] != {"x": 0, "y": 0}, moved

    # The request goes on to the server now, as the browser sent it.
    assert len(held) == 1
    assert _placed(held[0]["canvas_data"]) == {"n-own": {"x": 0, "y": 0}}
    late = pw_api(page, "POST", f"/reservations/{rid}/fork/save", json=held[0], allow_errors=True)
    assert late.status_code == 409, late.text
    assert late.json()["detail"]["error"] == "fork_canvas_superseded", late.text
    assert _placed(_stored(lab, rid)) == moved
    assert _versions(lab, rid) == versions

    # The next Commit is taken, and the note about the first one goes.
    page.unroute(save_url, answer_503)
    with page.expect_response(save_url, timeout=WAIT_MS) as saved:
        commit.click()
    assert saved.value.status == 200, saved.value.text()
    expect(page.get_by_text(MAY_BE_STORED, exact=True)).to_have_count(0, timeout=WAIT_MS)
    assert _placed(_stored(lab, rid)) == moved


def test_a_commit_stored_late_does_not_replace_the_canvas_its_edit_was_undone_to(
    pw_page, lab, cleanup
):
    """The edge layer is part of the canvas, and its buttons bring back the same canvas."""
    page = pw_page
    rid, commit, _ = _open_live_edit(page, lab, cleanup, [device_node("n-own", lab.a, 0, 0)])
    versions = _versions(lab, rid)
    save_url = re.compile(rf".*/api/reservations/{rid}/fork/save$")
    held: list[dict] = []

    def answer_503(route) -> None:
        held.append(route.request.post_data_json)
        route.fulfill(status=503, json={"detail": "Failed to contact cabling service: ReadTimeout"})

    page.route(save_url, answer_503)
    page.get_by_role("button", name=re.compile(r"^L1:")).click()
    commit.click()
    expect(page.get_by_text(MAY_BE_STORED, exact=True)).to_be_visible(timeout=WAIT_MS)
    expect(commit).to_be_enabled(timeout=WAIT_MS)
    with page.expect_response(
        lambda r: (
            _is_draft_put(r.request)
            and r.request.post_data_json["canvas_data"]["selectedEdgeLayer"] == "L2"
        ),
        timeout=WAIT_MS,
    ) as put:
        page.get_by_role("button", name=re.compile(r"^L2:")).click()
    assert put.value.status == 200, put.value.text()
    expect(page.get_by_text("Draft saved", exact=True)).to_be_visible(timeout=WAIT_MS)

    assert len(held) == 1
    assert held[0]["canvas_data"]["selectedEdgeLayer"] == "L1"
    late = pw_api(page, "POST", f"/reservations/{rid}/fork/save", json=held[0], allow_errors=True)
    assert late.status_code == 409, late.text
    assert late.json()["detail"]["error"] == "fork_canvas_superseded", late.text
    assert _stored(lab, rid)["selectedEdgeLayer"] == "L2"
    assert _versions(lab, rid) == versions


def test_an_older_draft_refused_does_not_say_saved_while_a_newer_one_is_out(pw_page, lab, cleanup):
    page = pw_page
    rid, _, _ = _open_live_edit(page, lab, cleanup, [device_node("n-own", lab.a, 0, 0)])
    url = re.compile(rf".*/api/reservations/{rid}/fork/canvas$")
    saved = page.get_by_text("Draft saved", exact=True)

    def choose(layer: str) -> None:
        page.get_by_role("button", name=re.compile(rf"^{layer}:")).click()

    with _Held(page, "PUT", url) as put:
        for layer in ("L1", "L3"):
            with page.expect_request(put.matches, timeout=WAIT_MS) as sent:
                choose(layer)
            assert sent.value.post_data_json["canvas_data"]["selectedEdgeLayer"] == layer
        choose("L2")
        older, newer = put.routes
        put.routes.clear()
        newer_answer = newer.fetch()
        assert newer_answer.status == 200, newer_answer.text()
        older_answer = older.fetch()
        assert older_answer.status == 409, older_answer.text()
        with page.expect_response(url, timeout=WAIT_MS):
            older.fulfill(response=older_answer)
        # Past the autosave's delay: nothing but the newer draft's answer can settle it.
        page.wait_for_timeout(PAST_THE_AUTOSAVE_MS)
        assert _stored(lab, rid)["selectedEdgeLayer"] == "L3"
        expect(saved).to_have_count(0)
        newer.fulfill(response=newer_answer)
        with page.expect_response(lambda r: put.matches(r.request), timeout=WAIT_MS) as last:
            with page.expect_request(put.matches, timeout=WAIT_MS):
                pass
            put.release()
    assert last.value.status == 200, last.value.text()
    expect(saved).to_be_visible(timeout=WAIT_MS)
    assert _stored(lab, rid)["selectedEdgeLayer"] == "L2"


def test_a_draft_that_arrives_after_the_commit_does_not_replace_its_canvas(pw_page, lab, cleanup):
    page = pw_page
    rid, commit, drafts = _open_live_edit(page, lab, cleanup, [device_node("n-own", lab.a, 0, 0)])
    with _Held(page, "PUT", re.compile(rf".*/api/reservations/{rid}/fork/canvas$")) as put:
        with page.expect_request(put.matches, timeout=WAIT_MS) as first:
            _drag(page, 60, 40)
        older = _placed(first.value.post_data_json["canvas_data"])
        _drag(page, 60, 40)
        with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith(f"{rid}/fork/save"),
            timeout=WAIT_MS,
        ) as saved:
            commit.click()
        assert saved.value.status == 200, saved.value.text()
        expect(commit).to_be_enabled(timeout=WAIT_MS)
        committed = _placed(saved.value.request.post_data_json["canvas_data"])
        assert committed != older
        _leave(page)
        assert put.routes, "the draft was not held"
        with page.expect_response(lambda r: put.matches(r.request), timeout=WAIT_MS) as late:
            put.release()
    assert late.value.status == 409, late.value.text()
    assert late.value.json()["detail"]["error"] == "fork_canvas_superseded"
    assert _placed(_stored(lab, rid)) == committed
    assert len(drafts) == 1
