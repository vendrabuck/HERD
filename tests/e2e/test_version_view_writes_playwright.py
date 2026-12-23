"""Playwright e2e: no write and no booking the editor makes acts on a version that is only
on screen to be read (issues #2241 and #2242; TOPO-UI-41, TOPO-UIFORK-14).

- Reserve during a preview: version 1 holds devices A and B, the stored canvas A alone.
  While version 1 is on screen, Reserve Topology still counts one device, says why it is
  not available, and pressing it opens no dialog and sends no booking. After Exit the same
  button books device A, read back through the API.
- A Save refused under a preview: the Save is held in the browser, version 1 is put on
  screen, another person's save is made through the API, and the held Save goes on and is
  refused (409 `topology_changed`). The dialog stands over the person's own canvas, and
  Overwrite stores that one: the topology read back by the API holds their nodes, not
  version 1's.
- Restore then Commit in live edit: the restore's inventory read is held in the browser.
  Until it answers no Commit is offered, and no fork save, draft, or device change is
  sent; then a Commit sends the restored canvas.
- A restore whose answer is lost: the stack stores it and the browser never hears of it.
  The canvas from before it can be neither moved, committed, nor sent as a draft, on
  leaving included. Back in the editor without a reload, the restored draft is on screen,
  and the next edit is made to it (TOPO-UIFORK-15, TOPO-UIFORK-16).
- The editor left after an autosaved edit and opened again without a reload shows that
  edit, and the next one keeps it (TOPO-UIFORK-16).
- Restore while a Commit is out (#2289): the Commit's device change is held in the browser.
  Restore says why it is not available and opens no dialog; once the Commit has ended it
  restores, and the restored draft is the stored one.

Every step waits on its own request or answer, and every effect is read back through the
API. The tests create what they need through the API (`editor_lab.py`) and take it down
with its checked helpers.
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
BATCH_ROUTE = re.compile(r".*/api/inventory/devices/batch$")


@pytest.fixture
def lab(pw_page):
    """Sign in, then two fresh palette devices, torn down after the test."""
    pw_login(pw_page)
    token = pw_token(pw_page)
    assert token, "no access token in localStorage after the sign-in"
    lab = Lab(StackApi(token), "versionview")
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


def _save_through_api(api: StackApi, topology_id: str, canvas: dict) -> dict:
    revision = api.call("GET", f"/cabling/topologies/{topology_id}").json()["revision"]
    return api.call(
        "PUT",
        f"/cabling/topologies/{topology_id}",
        json={"canvas_data": canvas, "expected_revision": revision},
    ).json()


def _node_ids(canvas: dict) -> list[str]:
    return [node["id"] for node in canvas["nodes"]]


def _version_row(page, number: int):
    return page.locator("aside div.px-4").filter(has=page.get_by_text(f"v{number}", exact=True))


def _move_node(page, node_id: str, dx: int, dy: int) -> None:
    """Drag the node where it stands. A read-only canvas gives its nodes no pointer events,
    so there the same gesture moves nothing; elsewhere the caller waits for its draft PUT."""
    box = page.locator(f'[data-id="{node_id}"]').bounding_box()
    assert box is not None, f"{node_id} is not on screen"
    x, y = box["x"] + box["width"] / 2, box["y"] + 12
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x + dx, y + dy, steps=8)
    page.mouse.up()


def _is_draft_put(response) -> bool:
    return response.request.method == "PUT" and response.url.endswith("/fork/canvas")


def _positions(canvas: dict) -> dict:
    return {node["id"]: node["position"] for node in canvas["nodes"]}


def _leave_and_come_back(page) -> None:
    """Cancel, then the browser's Back: the same page, never reloaded."""
    page.evaluate("window.__sameDocument = true")
    page.get_by_role("button", name="Cancel", exact=True).click()
    page.wait_for_url("**/reservations", timeout=WAIT_MS)
    expect(page.locator(".react-flow")).to_have_count(0, timeout=WAIT_MS)
    page.go_back()
    wait_canvas_ready(page)
    assert page.evaluate("window.__sameDocument === true"), "the page was reloaded"


def _view_version_1(page) -> None:
    """Open History and put version 1 of the topology on screen."""
    page.get_by_role("button", name="History", exact=True).click()
    _version_row(page, 1).get_by_role("button", name="View", exact=True).click()
    expect(page.get_by_role("button", name="Exit preview (v1)", exact=True)).to_be_visible(
        timeout=WAIT_MS
    )


def _release(held: list) -> None:
    while held:
        try:
            held.pop().continue_()
        except PlaywrightError:
            # The page already gave the request up, or is gone.
            pass


def test_reserve_during_a_preview_books_nothing_and_after_exit_the_persons_canvas(
    pw_page, lab, cleanup
):
    page = pw_page
    topology_id = cleanup.topology(
        lab.name("topo"),
        {
            "nodes": [device_node("n-a", lab.a, 0, 0), device_node("n-b", lab.b, 400, 0)],
            "edges": [],
        },
    )
    _save_through_api(
        lab.api, topology_id, {"nodes": [device_node("n-a", lab.a, 0, 0)], "edges": []}
    )
    bookings: list[str] = []
    page.on(
        "request",
        lambda r: (
            bookings.append(r.url)
            if r.method == "POST" and r.url.rstrip("/").endswith("/api/reservations")
            else None
        ),
    )
    page.goto(f"{HOST_BASE_URL}/topology/{topology_id}")
    wait_canvas_ready(page)
    reserve = page.get_by_role("button", name="Reserve Topology (1 device)", exact=True)
    expect(reserve).to_be_enabled(timeout=WAIT_MS)

    _view_version_1(page)
    expect(page.locator(".react-flow__node")).to_have_count(2, timeout=WAIT_MS)
    reason = "Not available while you view v1. Exit the preview first, or restore v1."
    for name in ("Reserve Topology (1 device)", "Save", "Save as Template"):
        control = page.get_by_role("button", name=name, exact=True)
        expect(control).to_have_attribute("aria-disabled", "true")
        expect(control).to_have_accessible_description(reason)
    # From the keyboard: the control keeps its place in the tab order, and does nothing.
    reserve.focus()
    page.keyboard.press("Enter")
    expect(reserve).to_be_focused()
    expect(page.locator("dialog[open]")).to_have_count(0)

    page.get_by_role("button", name="Exit preview (v1)", exact=True).click()
    expect(page.locator(".react-flow__node")).to_have_count(1, timeout=WAIT_MS)
    assert bookings == []
    reserve.click()
    dialog = page.locator("dialog[open]")
    expect(dialog.get_by_text("1 device selected", exact=True)).to_be_visible(timeout=WAIT_MS)
    with page.expect_response(
        lambda r: r.request.method == "POST" and r.url.rstrip("/").endswith("/api/reservations"),
        timeout=WAIT_MS,
    ) as created:
        dialog.get_by_role("button", name="Create", exact=True).click()
    assert created.value.status in (200, 201), created.value.text()
    reservation_id = created.value.json()["id"]
    cleanup.reservation_ids.append(reservation_id)
    booked = lab.api.call("GET", f"/reservations/{reservation_id}").json()
    assert booked["device_ids"] == [lab.a.id], booked


def test_an_overwrite_after_a_save_refused_under_a_preview_stores_the_persons_canvas(
    pw_page, lab, cleanup
):
    page = pw_page
    topology_id = cleanup.topology(
        lab.name("topo"), {"nodes": [device_node("n-v1", lab.b, 0, 0)], "edges": []}
    )
    _save_through_api(
        lab.api, topology_id, {"nodes": [device_node("n-own", lab.a, 0, 0)], "edges": []}
    )
    save_route = re.compile(rf".*/api/cabling/topologies/{topology_id}$")
    held: list = []

    def hold_the_first_put(route) -> None:
        if route.request.method == "PUT" and not held:
            held.append(route)
        else:
            route.continue_()

    page.goto(f"{HOST_BASE_URL}/topology/{topology_id}")
    wait_canvas_ready(page)
    own = page.locator('[data-id="n-own"]')
    old = page.locator('[data-id="n-v1"]')
    expect(own).to_be_visible(timeout=WAIT_MS)
    page.route(save_route, hold_the_first_put)
    try:
        with page.expect_request(
            lambda r: r.method == "PUT" and save_route.match(r.url) is not None, timeout=WAIT_MS
        ):
            page.get_by_role("button", name="Save", exact=True).click()
        _view_version_1(page)
        expect(old).to_be_visible(timeout=WAIT_MS)
        theirs = _save_through_api(
            lab.api, topology_id, {"nodes": [device_node("n-theirs", lab.b, 50, 50)], "edges": []}
        )
        with page.expect_response(
            lambda r: r.request.method == "PUT" and save_route.match(r.url) is not None,
            timeout=WAIT_MS,
        ) as refused:
            _release(held)
        assert refused.value.status == 409, refused.value.text()
        page.unroute(save_route)
    finally:
        _release(held)

    # The dialog stands over the canvas it speaks of.
    dialog = page.locator("dialog[open]")
    expect(dialog).to_have_accessible_name("Topology changed", timeout=WAIT_MS)
    expect(page.get_by_text("Exit preview (v1)", exact=True)).to_have_count(0)
    expect(own).to_be_visible()
    expect(old).to_have_count(0)
    with page.expect_response(
        lambda r: r.request.method == "PUT" and save_route.match(r.url) is not None,
        timeout=WAIT_MS,
    ) as overwritten:
        dialog.get_by_role("button", name="Overwrite", exact=True).click()
    assert overwritten.value.status == 200, overwritten.value.text()
    assert overwritten.value.request.post_data_json["expected_revision"] == theirs["revision"]
    stored = lab.api.call("GET", f"/cabling/topologies/{topology_id}").json()["canvas_data"]
    assert _node_ids(stored) == ["n-own"], stored
    assert "isPreview" not in stored["nodes"][0]["data"], stored


def test_a_restore_offers_no_commit_until_its_canvas_is_loaded(pw_page, lab, cleanup):
    page = pw_page
    topology_id = cleanup.topology(
        lab.name("topo"), {"nodes": [device_node("n-draft", lab.a, 0, 0)], "edges": []}
    )
    # The version holds two devices and every other canvas here one, so the inventory read
    # of the version's canvas is told apart from any other by its body.
    old_canvas = {
        "nodes": [device_node("n-old", lab.a, 300, 300), device_node("n-old-b", lab.b, 600, 300)],
        "edges": [],
    }
    booked = {lab.a.id, lab.b.id}
    rid = cleanup.reservation(sorted(booked), topology_id, lab.name("res"))
    assert lab.wait_active(rid) == "ACTIVE"
    committed = lab.api.call(
        "POST",
        f"/reservations/{rid}/fork/save",
        json={"canvas_data": old_canvas},
    ).json()
    old_version = committed["version_number"]
    lab.api.call(
        "PUT",
        f"/reservations/{rid}/fork/canvas",
        json={"canvas_data": {"nodes": [device_node("n-draft", lab.a, 0, 0)], "edges": []}},
    )

    writes: list[str] = []

    def note_write(request) -> None:
        if f"/api/reservations/{rid}" in request.url and request.method in ("PUT", "POST", "PATCH"):
            writes.append(f"{request.method} {request.url.split(rid)[1]}")

    page.on("request", note_write)
    page.goto(f"{HOST_BASE_URL}/topology/{topology_id}?reservationId={rid}")
    wait_canvas_ready(page)
    commit = page.get_by_role("button", name="Commit to reservation", exact=True)
    expect(commit).to_be_enabled(timeout=WAIT_MS)
    page.get_by_role("button", name="History", exact=True).click()
    row = _version_row(page, old_version)
    row.get_by_role("button", name="Preview", exact=True).click()
    expect(page.locator('[data-id="n-old"]')).to_be_visible(timeout=WAIT_MS)

    def reads_the_version(request) -> bool:
        return (
            BATCH_ROUTE.match(request.url) is not None
            and set(request.post_data_json["device_ids"]) == booked
        )

    held: list = []

    def hold_the_version_read(route) -> None:
        if reads_the_version(route.request):
            held.append(route)
        else:
            route.continue_()

    # The preview's own read of the version has answered: its canvas is on screen.
    page.route(BATCH_ROUTE, hold_the_version_read)
    try:
        row.get_by_role("button", name="Restore", exact=True).click()
        with page.expect_request(reads_the_version, timeout=WAIT_MS):
            page.locator("dialog[open]").get_by_role("button", name="Restore", exact=True).click()
        # The restore is stored, and its canvas is still loading.
        expect(commit).to_have_count(0)
        restore_path = [w for w in writes if w.endswith("/restore")]
        assert len(restore_path) == 1 and writes == restore_path, writes
        page.unroute(BATCH_ROUTE)
    finally:
        _release(held)

    expect(commit).to_be_enabled(timeout=WAIT_MS)
    assert writes == restore_path, writes
    with page.expect_response(
        lambda r: r.request.method == "POST" and r.url.endswith(f"/reservations/{rid}/fork/save"),
        timeout=WAIT_MS,
    ) as saved:
        commit.click()
    assert saved.value.status == 200, saved.value.text()
    assert _node_ids(saved.value.request.post_data_json["canvas_data"]) == ["n-old", "n-old-b"]
    # The button reads its own label again once the whole commit has ended.
    expect(commit).to_be_enabled(timeout=WAIT_MS)
    stored = lab.api.call("GET", f"/reservations/{rid}/fork").json()["canvas_data"]
    assert _node_ids(stored) == ["n-old", "n-old-b"], stored
    assert set(lab.api.call("GET", f"/reservations/{rid}").json()["device_ids"]) == booked


def test_after_a_restore_whose_answer_is_lost_nothing_replaces_the_restored_draft(
    pw_page, lab, cleanup
):
    page = pw_page
    topology_id = cleanup.topology(
        lab.name("topo"), {"nodes": [device_node("n-draft", lab.a, 0, 0)], "edges": []}
    )
    rid = cleanup.reservation([lab.a.id], topology_id, lab.name("res"))
    assert lab.wait_active(rid) == "ACTIVE"
    old_version = lab.api.call(
        "POST",
        f"/reservations/{rid}/fork/save",
        json={"canvas_data": {"nodes": [device_node("n-old", lab.a, 300, 300)], "edges": []}},
    ).json()["version_number"]
    lab.api.call(
        "PUT",
        f"/reservations/{rid}/fork/canvas",
        json={"canvas_data": {"nodes": [device_node("n-draft", lab.a, 0, 0)], "edges": []}},
    )

    def stored_draft() -> list[str]:
        return _node_ids(lab.api.call("GET", f"/reservations/{rid}/fork").json()["canvas_data"])

    writes: list[str] = []

    def note_write(request) -> None:
        if f"/api/reservations/{rid}" in request.url and request.method in ("PUT", "POST", "PATCH"):
            writes.append(f"{request.method} {request.url.split(rid)[1]}")

    answered: list[int] = []

    def store_and_lose_the_answer(route) -> None:
        answered.append(route.fetch().status)
        route.abort("connectionreset")

    editor = f"{HOST_BASE_URL}/topology/{topology_id}?reservationId={rid}"
    page.on("request", note_write)
    page.goto(editor)
    wait_canvas_ready(page)
    commit = page.get_by_role("button", name="Commit to reservation", exact=True)
    expect(commit).to_be_enabled(timeout=WAIT_MS)
    restore_route = re.compile(rf".*/api/reservations/{rid}/fork/versions/[^/]+/restore$")
    page.route(restore_route, store_and_lose_the_answer)
    page.get_by_role("button", name="History", exact=True).click()
    _version_row(page, old_version).get_by_role("button", name="Restore", exact=True).click()
    page.locator("dialog[open]").get_by_role("button", name="Restore", exact=True).click()

    expect(page.get_by_text(f"v{old_version} may already be stored as the draft")).to_be_visible(
        timeout=WAIT_MS
    )
    assert answered == [200]
    assert stored_draft() == ["n-old"]
    expect(page.locator('[data-id="n-draft"]')).to_be_visible()
    expect(commit).to_be_disabled()
    page.unroute(restore_route)

    # The drag moves nothing on the held canvas, so no draft is owed: none is sent once the
    # autosave's two seconds have passed, and none by the flush on leaving. On a canvas not
    # held it would send one.
    _move_node(page, "n-draft", 80, 60)
    page.wait_for_timeout(2500)
    only_the_restore = [w for w in writes if w.endswith("/restore")]
    assert len(only_the_restore) == 1 and writes == only_the_restore, writes
    _leave_and_come_back(page)
    assert writes == only_the_restore, writes
    assert stored_draft() == ["n-old"]

    expect(page.locator('[data-id="n-old"]')).to_be_visible(timeout=WAIT_MS)
    expect(page.locator('[data-id="n-draft"]')).to_have_count(0)
    expect(commit).to_be_enabled(timeout=WAIT_MS)
    with page.expect_response(_is_draft_put, timeout=WAIT_MS) as put:
        _move_node(page, "n-old", 80, 60)
    assert put.value.status == 200, put.value.text()
    assert stored_draft() == ["n-old"]


def test_the_live_editor_opened_again_keeps_the_edit_stored_before(pw_page, lab, cleanup):
    page = pw_page
    topology_id = cleanup.topology(
        lab.name("topo"),
        {
            "nodes": [device_node("n-a", lab.a, 0, 0), device_node("n-b", lab.b, 500, 0)],
            "edges": [],
        },
    )
    rid = cleanup.reservation([lab.a.id, lab.b.id], topology_id, lab.name("res"))
    assert lab.wait_active(rid) == "ACTIVE"

    def stored() -> dict:
        return _positions(lab.api.call("GET", f"/reservations/{rid}/fork").json()["canvas_data"])

    page.goto(f"{HOST_BASE_URL}/topology/{topology_id}?reservationId={rid}")
    wait_canvas_ready(page)
    expect(page.get_by_role("button", name="Commit to reservation", exact=True)).to_be_enabled(
        timeout=WAIT_MS
    )
    opened = stored()
    with page.expect_response(_is_draft_put, timeout=WAIT_MS) as first:
        _move_node(page, "n-a", 60, 120)
    assert first.value.status == 200, first.value.text()
    after_first = stored()
    assert after_first["n-a"] != opened["n-a"], after_first

    _leave_and_come_back(page)
    with page.expect_response(_is_draft_put, timeout=WAIT_MS) as second:
        _move_node(page, "n-b", 40, 100)
    assert second.value.status == 200, second.value.text()
    after_second = stored()
    assert after_second["n-b"] != after_first["n-b"], after_second
    assert after_second["n-a"] == after_first["n-a"], after_second


def test_restore_waits_for_a_commit_that_is_out(pw_page, lab, cleanup):
    page = pw_page
    topology_id = cleanup.topology(
        lab.name("topo"), {"nodes": [device_node("n-draft", lab.a, 0, 0)], "edges": []}
    )
    rid = cleanup.reservation([lab.a.id], topology_id, lab.name("res"))
    assert lab.wait_active(rid) == "ACTIVE"
    old_version = lab.api.call(
        "POST",
        f"/reservations/{rid}/fork/save",
        json={"canvas_data": {"nodes": [device_node("n-old", lab.a, 300, 300)], "edges": []}},
    ).json()["version_number"]
    # The draft holds a device the reservation does not: a Commit changes its devices first.
    lab.api.call(
        "PUT",
        f"/reservations/{rid}/fork/canvas",
        json={
            "canvas_data": {
                "nodes": [device_node("n-draft", lab.a, 0, 0), device_node("n-new", lab.b, 500, 0)],
                "edges": [],
            }
        },
    )
    page.goto(f"{HOST_BASE_URL}/topology/{topology_id}?reservationId={rid}")
    wait_canvas_ready(page)
    commit = page.get_by_role("button", name="Commit to reservation", exact=True)
    expect(commit).to_be_enabled(timeout=WAIT_MS)
    page.get_by_role("button", name="History", exact=True).click()
    restore = _version_row(page, old_version).get_by_role("button", name="Restore", exact=True)

    held: list = []
    device_change = re.compile(rf".*/api/reservations/{rid}$")

    def hold_the_device_change(route) -> None:
        if route.request.method == "PATCH":
            held.append(route)
        else:
            route.continue_()

    page.route(device_change, hold_the_device_change)
    try:
        with page.expect_request(
            lambda r: r.method == "PATCH" and device_change.match(r.url) is not None,
            timeout=WAIT_MS,
        ):
            commit.click()
        expect(restore).to_have_attribute("aria-disabled", "true")
        expect(restore).to_have_accessible_description(
            "Not available while a Commit is under way. Restore once it has ended."
        )
        restore.focus()
        page.keyboard.press("Enter")
        expect(restore).to_be_focused()
        expect(page.locator("dialog[open]")).to_have_count(0)
        with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith(f"{rid}/fork/save"),
            timeout=WAIT_MS,
        ) as saved:
            _release(held)
        assert saved.value.status == 200, saved.value.text()
        page.unroute(device_change)
    finally:
        _release(held)

    # The button reads its own label again once the whole Commit has ended.
    expect(commit).to_be_enabled(timeout=WAIT_MS)
    expect(restore).not_to_have_attribute("aria-disabled", "true")
    restore.click()
    page.locator("dialog[open]").get_by_role("button", name="Restore", exact=True).click()
    expect(page.locator('[data-id="n-old"]')).to_be_visible(timeout=WAIT_MS)
    expect(commit).to_be_enabled(timeout=WAIT_MS)
    fork = lab.api.call("GET", f"/reservations/{rid}/fork").json()
    assert _node_ids(fork["canvas_data"]) == ["n-old"], fork
    assert fork["draft_restored_from_id"] is not None, fork
