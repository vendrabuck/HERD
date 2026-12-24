"""Playwright e2e: a Commit in live edit holds the canvas until its last answer, so it
neither replaces a newer draft nor leaves an edit unsent (issues #2288 and #2308;
TOPO-UIFORK-18).

- The Commit waits on its device change, held in the browser. The page says that the canvas
  is read-only, and React Flow's lock button is gone. A drag, the Delete key, a double click
  on an element's label, and an edge layer button change nothing, no control of the toolbar
  moves, and no draft is sent past the autosave's delay. After the answer the page is left at
  once: the stored draft is the canvas the Commit carried. Back in the editor a drag is an
  edit again, and is stored.
- The Commit is pressed from the keyboard with a drag under way, and waits on its fork save,
  held in the browser. The node stays where the click found it while the pointer goes on.
  After the answer the page is left at once, with the same outcome.
- The Commit is pressed by a click that moves no focus, with a rename still open. The canvas
  it carries has the new name, and so has the stored draft.
- The Commit is pressed with the browser offline. The page says that nothing was committed,
  nothing is sent, and the canvas takes edits. Pressed again online, it stores them.

Each held request is waited for before anything is tried, and the draft is read back through
the API. The tests create what they need (`editor_lab.py`) and take it down with its checked
helpers.
"""

from __future__ import annotations

import re

import pytest
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, pw_login, pw_token
from .editor_checks import wait_canvas_ready
from .editor_lab import Cleanup, Lab, StackApi, device_node

pytestmark = pytest.mark.timeout(240)

WAIT_MS = 30_000
# The autosave sends a draft two seconds after the last edit (FORK_AUTOSAVE_DELAY_MS).
PAST_THE_AUTOSAVE_MS = 2500
NOTICE = "The canvas is read-only until this Commit has ended, so that no edit is lost."
SEGMENT = {
    "id": "n-seg",
    "type": "networkElementNode",
    "position": {"x": 200, "y": 260},
    "data": {
        "element": {
            "id": "2f0f3d1e-5f0b-4a57-9d38-0c6f5b0e2288",
            "element_type": "vlan_segment",
            "label": "held segment",
            "attrs": {},
        }
    },
}


@pytest.fixture
def lab(pw_page):
    """Sign in, then two fresh palette devices, torn down after the test."""
    pw_login(pw_page)
    token = pw_token(pw_page)
    assert token, "no access token in localStorage after the sign-in"
    lab = Lab(StackApi(token), "commitholds")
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


def _placed(canvas: dict) -> dict:
    return {node["id"]: node["position"] for node in canvas["nodes"]}


def _box(page, node_id: str) -> dict:
    box = page.locator(f'[data-id="{node_id}"]').bounding_box()
    assert box is not None, f"{node_id} is not on screen"
    return box


def _apart(page) -> tuple[float, float]:
    """How far apart the two devices are on screen: a drag that moves no node may still
    pan the view, which moves both alike."""
    own, new = _box(page, "n-own"), _box(page, "n-new")
    return new["x"] - own["x"], new["y"] - own["y"]


def _grab(page, node_id: str) -> tuple[float, float]:
    """Press the mouse near the node's lower edge, clear of the live-edit bar, which lies
    over the top of the canvas, and of the handle in the middle; where it was pressed."""
    box = _box(page, node_id)
    x, y = box["x"] + box["width"] * 0.7, box["y"] + box["height"] - 12
    page.mouse.move(x, y)
    page.mouse.down()
    return x, y


def _toolbar(page) -> list[float]:
    """Where the controls on both sides of "Connect selected" are."""
    names = (re.compile(r"^L1:"), "Quick connect", "Connect selected", "History", "Clear canvas")
    boxes = [page.get_by_role("button", name=name, exact=True).bounding_box() for name in names]
    assert None not in boxes, boxes
    return [box["x"] for box in boxes]


def _is_draft_put(request) -> bool:
    return request.method == "PUT" and request.url.endswith("/fork/canvas")


class _Held:
    """Holds the requests of one method and URL in the browser until released."""

    def __init__(self, page, method: str, url: re.Pattern) -> None:
        self.page, self.method, self.url = page, method, url
        self.routes: list = []

    def matches(self, request) -> bool:
        return request.method == self.method and self.url.match(request.url) is not None

    def __enter__(self) -> _Held:
        self.page.route(self.url, self._hold)
        return self

    def _hold(self, route) -> None:
        if self.matches(route.request):
            self.routes.append(route)
        else:
            route.continue_()

    def release(self) -> None:
        self.page.unroute(self.url, self._hold)
        while self.routes:
            try:
                self.routes.pop().continue_()
            except PlaywrightError:
                # The page already gave the request up, or is gone.
                pass

    def __exit__(self, *exc) -> None:
        self.release()


def _open_live_edit(page, lab, cleanup, nodes: list[dict]) -> tuple[str, object, list]:
    """An ACTIVE reservation of device `a`, its draft holding `nodes`, open in live edit.
    Answers its id, its Commit button, and the list every draft PUT is noted in."""
    topology_id = cleanup.topology(
        lab.name("topo"), {"nodes": [device_node("n-own", lab.a, 0, 0)], "edges": []}
    )
    rid = cleanup.reservation([lab.a.id], topology_id, lab.name("res"))
    assert lab.wait_active(rid) == "ACTIVE"
    lab.api.call(
        "PUT",
        f"/reservations/{rid}/fork/canvas",
        json={"canvas_data": {"nodes": nodes, "edges": [], "selectedEdgeLayer": "L2"}},
    )
    drafts: list = []
    page.on("request", lambda r: drafts.append(r.url) if _is_draft_put(r) else None)
    page.goto(f"{HOST_BASE_URL}/topology/{topology_id}?reservationId={rid}")
    wait_canvas_ready(page)
    commit = page.get_by_role("button", name="Commit to reservation", exact=True)
    expect(commit).to_be_enabled(timeout=WAIT_MS)
    return rid, commit, drafts


def _stored(lab, rid: str) -> dict:
    return lab.api.call("GET", f"/reservations/{rid}/fork").json()["canvas_data"]


def _leave(page) -> None:
    page.get_by_role("button", name="Cancel", exact=True).click()
    page.wait_for_url("**/reservations", timeout=WAIT_MS)
    expect(page.locator(".react-flow")).to_have_count(0, timeout=WAIT_MS)


def test_no_edit_can_be_made_while_a_commit_waits_on_its_device_change(pw_page, lab, cleanup):
    page = pw_page
    # Device `b` is not booked yet, so the Commit changes the reservation's devices first.
    nodes = [device_node("n-own", lab.a, 0, 0), device_node("n-new", lab.b, 400, 0), SEGMENT]
    rid, commit, drafts = _open_live_edit(page, lab, cleanup, nodes)
    # Selected before the Commit, so the Delete key has something to delete.
    _grab(page, "n-new")
    page.mouse.up()
    expect(page.locator('[data-id="n-new"]')).to_have_class(re.compile(r"\bselected\b"))
    lock = page.locator(".react-flow__controls-interactive")
    expect(lock).to_have_count(1)
    layer = page.get_by_role("button", name=re.compile(r"^L1:"))
    toolbar = _toolbar(page)

    with _Held(page, "PATCH", re.compile(rf".*/api/reservations/{rid}$")) as change:
        with page.expect_request(change.matches, timeout=WAIT_MS):
            commit.click()
        expect(page.get_by_text(NOTICE, exact=True)).to_be_visible(timeout=WAIT_MS)
        # React Flow's own lock button would make the canvas interactive again.
        expect(lock).to_have_count(0)
        assert _toolbar(page) == pytest.approx(toolbar, abs=0.5)
        apart = _apart(page)
        x, y = _grab(page, "n-own")
        page.mouse.move(x + 90, y + 70, steps=8)
        page.mouse.up()
        page.keyboard.press("Delete")
        label = page.get_by_role("button", name="Edit label for held segment")
        spot = label.bounding_box()
        assert spot is not None
        page.mouse.dblclick(spot["x"] + spot["width"] / 2, spot["y"] + spot["height"] / 2)
        expect(page.get_by_role("textbox", name=re.compile(r"^Label for "))).to_have_count(0)
        expect(layer).to_have_attribute("aria-disabled", "true")
        expect(layer).to_have_accessible_description(
            "Not available while the canvas is read-only for a Commit."
        )
        layer.focus()
        page.keyboard.press("Enter")
        expect(layer).to_have_attribute("aria-pressed", "false")
        page.wait_for_timeout(PAST_THE_AUTOSAVE_MS)
        expect(page.locator(".react-flow__node")).to_have_count(3)
        assert _apart(page) == pytest.approx(apart, abs=0.5)
        assert drafts == []
        with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith(f"{rid}/fork/save"),
            timeout=WAIT_MS,
        ) as saved:
            change.release()
    assert saved.value.status == 200, saved.value.text()
    expect(commit).to_be_enabled(timeout=WAIT_MS)
    expect(page.get_by_text(NOTICE, exact=True)).to_have_count(0)
    _leave(page)

    carried = saved.value.request.post_data_json["canvas_data"]
    assert _placed(carried) == {n["id"]: n["position"] for n in nodes}
    stored = _stored(lab, rid)
    assert _placed(stored) == _placed(carried), stored
    assert stored["selectedEdgeLayer"] == "L2", stored
    assert drafts == []

    # The Commit has ended: a drag is an edit again.
    page.go_back()
    wait_canvas_ready(page)
    expect(commit).to_be_enabled(timeout=WAIT_MS)
    with page.expect_response(lambda r: _is_draft_put(r.request), timeout=WAIT_MS) as put:
        x, y = _grab(page, "n-own")
        page.mouse.move(x + 90, y + 70, steps=8)
        page.mouse.up()
    assert put.value.status == 200, put.value.text()
    moved = _placed(_stored(lab, rid))
    assert moved["n-own"] != {"x": 0, "y": 0}, moved
    assert moved["n-new"] == {"x": 400, "y": 0}, moved


def test_a_drag_under_way_when_commit_is_pressed_stops_where_the_commit_found_it(
    pw_page, lab, cleanup
):
    page = pw_page
    nodes = [device_node("n-own", lab.a, 0, 0), SEGMENT]
    rid, commit, _ = _open_live_edit(page, lab, cleanup, nodes)

    with _Held(page, "POST", re.compile(rf".*/api/reservations/{rid}/fork/save$")) as save:
        x, y = _grab(page, "n-own")
        page.mouse.move(x + 40, y + 30, steps=4)
        commit.focus()
        with page.expect_request(save.matches, timeout=WAIT_MS) as pressed:
            page.keyboard.press("Enter")
        expect(page.get_by_text(NOTICE, exact=True)).to_be_visible(timeout=WAIT_MS)
        carried = pressed.value.post_data_json["canvas_data"]
        assert _placed(carried)["n-own"] != {"x": 0, "y": 0}, "the drag had not begun"
        at_click = _box(page, "n-own")
        page.mouse.move(x + 160, y + 120, steps=8)
        page.mouse.up()
        assert _box(page, "n-own") == at_click
        with page.expect_response(lambda r: save.matches(r.request), timeout=WAIT_MS) as saved:
            save.release()
    assert saved.value.status == 200, saved.value.text()
    expect(commit).to_be_enabled(timeout=WAIT_MS)
    assert _box(page, "n-own") == at_click
    _leave(page)
    stored = _stored(lab, rid)
    assert _placed(stored) == _placed(carried), stored


def test_a_rename_still_open_is_in_the_commit_when_the_click_moves_no_focus(pw_page, lab, cleanup):
    page = pw_page
    nodes = [device_node("n-own", lab.a, 0, 0), SEGMENT]
    rid, commit, _ = _open_live_edit(page, lab, cleanup, nodes)
    page.get_by_role("button", name="Edit label for held segment").dblclick()
    field = page.get_by_role("textbox", name=re.compile(r"^Label for "))
    field.fill("renamed segment")
    expect(field).to_be_focused()

    with page.expect_response(
        lambda r: r.request.method == "POST" and r.url.endswith(f"{rid}/fork/save"),
        timeout=WAIT_MS,
    ) as saved:
        # A mouse click would take the focus from the field, which stores its text.
        commit.evaluate("button => button.click()")
    assert saved.value.status == 200, saved.value.text()
    expect(commit).to_be_enabled(timeout=WAIT_MS)
    expect(page.get_by_role("button", name="Edit label for renamed segment")).to_be_visible()
    _leave(page)
    for canvas in (saved.value.request.post_data_json["canvas_data"], _stored(lab, rid)):
        labels = {
            node["id"]: node["data"].get("element", {}).get("label") for node in canvas["nodes"]
        }
        assert labels["n-seg"] == "renamed segment", labels


def test_a_commit_pressed_offline_is_not_sent_and_holds_nothing(pw_page, lab, cleanup):
    page = pw_page
    nodes = [device_node("n-own", lab.a, 0, 0), SEGMENT]
    rid, commit, _ = _open_live_edit(page, lab, cleanup, nodes)
    saves: list = []
    page.on("request", lambda r: saves.append(r) if r.url.endswith("/fork/save") else None)
    refusal = page.get_by_text("Nothing was committed, because the browser is offline.")

    page.context.set_offline(True)
    try:
        commit.click()
        expect(refusal).to_be_visible(timeout=WAIT_MS)
        expect(page.get_by_text(NOTICE, exact=True)).to_have_count(0)
        expect(commit).to_be_enabled()
        before = _box(page, "n-own")
        x, y = _grab(page, "n-own")
        page.mouse.move(x + 90, y + 70, steps=8)
        page.mouse.up()
        assert _box(page, "n-own") != before
    finally:
        page.context.set_offline(False)
    page.wait_for_function("navigator.onLine")
    # The refused Commit is not sent now either: the only save is the second press's.
    assert saves == []
    with page.expect_response(lambda r: r.url.endswith("/fork/save"), timeout=WAIT_MS) as saved:
        commit.click()
    assert saved.value.status == 200, saved.value.text()
    expect(refusal).to_have_count(0, timeout=WAIT_MS)
    expect(commit).to_be_enabled(timeout=WAIT_MS)
    _leave(page)
    assert len(saves) == 1
    carried = _placed(saves[0].post_data_json["canvas_data"])
    assert carried["n-own"] != {"x": 0, "y": 0}, carried
    assert _placed(_stored(lab, rid)) == carried
