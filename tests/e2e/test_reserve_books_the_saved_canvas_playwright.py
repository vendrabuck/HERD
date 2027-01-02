"""Playwright e2e: a booking made from the topology editor holds what the saved topology
holds (issue #2343; TOPO-UI-9).

- A device added and not saved: Reserve Topology asks first and sends nothing. Save and
  reserve stores the canvas and opens the form; the reservation and its drawing, read back
  through the API, hold the same devices.
- The topology saved elsewhere while the form is open: Create books nothing and asks, and
  the save it offers is then refused with the Topology changed dialog.
- The topology written after Create read it, while the booking is on its way (issue #2427;
  TOPO-UI-43): another canvas books nothing and the editor asks; a rename is booked on the
  page's second try, once. Deleted then (issue #2669), it books nothing either: the form
  stays open and shows the service's sentence.
- A person who may not save the topology is offered a clone instead of a save. The clone
  holds the canvas on screen, and the topology keeps its own.

Every step waits on its own request, answer, or dialog, and every effect is read back
through the API. The tests create what they need through the API (`editor_lab.py`) and take
it down with its checked helpers.
"""

from __future__ import annotations

import re
import uuid

import httpx
import pytest
from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, pw_login, pw_token
from .editor_checks import wait_canvas_ready
from .editor_lab import Cleanup, Lab, StackApi, device_node

pytestmark = pytest.mark.timeout(240)

WAIT_MS = 30_000
QUESTION = "Save before you reserve?"
# The minute now, as the form's datetime-local fields take it in the browser's zone.
NOW_AND_LATER_JS = """() => [0, 30].map((minutes) => {
  const at = new Date(Date.now() + minutes * 60000);
  return new Date(at.getTime() - at.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
})"""


@pytest.fixture
def lab(pw_page):
    """Sign in, then two fresh palette devices, torn down after the test."""
    pw_login(pw_page)
    token = pw_token(pw_page)
    assert token, "no access token in localStorage after the sign-in"
    lab = Lab(StackApi(token), "reservesaved")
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


def _device_ids(canvas: dict) -> set[str]:
    return {node["data"]["device"]["id"] for node in canvas["nodes"] if node["data"].get("device")}


def _is_booking(request) -> bool:
    return request.method == "POST" and request.url.rstrip("/").endswith("/api/reservations")


def _bookings_sent(page) -> list[str]:
    sent: list[str] = []
    page.on("request", lambda r: sent.append(r.url) if _is_booking(r) else None)
    return sent


def _dialog(page, name: str):
    return page.get_by_role("dialog", name=name, exact=True)


def test_a_device_added_and_not_saved_is_saved_before_it_is_booked(pw_page, lab, cleanup):
    page = pw_page
    topology_id = cleanup.topology(
        lab.name("topo"), {"nodes": [device_node("n-a", lab.a, 200, 200)], "edges": []}
    )
    bookings = _bookings_sent(page)
    page.goto(f"{HOST_BASE_URL}/topology/{topology_id}")
    wait_canvas_ready(page)
    page.get_by_label("Search devices", exact=True).fill(lab.suffix)
    page.get_by_role("button", name=f"Add to canvas: {lab.b.name}", exact=True).click()
    page.get_by_role("button", name="Reserve Topology (2 devices)", exact=True).click()

    question = _dialog(page, QUESTION)
    expect(question).to_be_visible(timeout=WAIT_MS)
    expect(page.locator("dialog[open]")).to_have_count(1)
    stored = lab.api.call("GET", f"/cabling/topologies/{topology_id}").json()
    assert _device_ids(stored["canvas_data"]) == {lab.a.id}
    question.get_by_role("button", name="Keep editing", exact=True).click()
    expect(page.locator("dialog[open]")).to_have_count(0, timeout=WAIT_MS)
    assert bookings == []

    page.get_by_role("button", name="Reserve Topology (2 devices)", exact=True).click()
    question.get_by_role("button", name="Save and reserve", exact=True).click()
    form = _dialog(page, "Create Reservation")
    expect(form.get_by_text("2 devices selected", exact=True)).to_be_visible(timeout=WAIT_MS)
    start, end = page.evaluate(NOW_AND_LATER_JS)
    form.locator("#res-start").fill(start)
    form.locator("#res-end").fill(end)
    assert bookings == []
    with page.expect_response(lambda r: _is_booking(r.request), timeout=WAIT_MS) as created:
        form.get_by_role("button", name="Create", exact=True).click()
    assert created.value.status in (200, 201), created.value.text()
    reservation_id = created.value.json()["id"]
    cleanup.reservation_ids.append(reservation_id)

    assert lab.wait_active(reservation_id) == "ACTIVE"
    booked = lab.api.call("GET", f"/reservations/{reservation_id}").json()
    drawing = lab.api.call("GET", f"/reservations/{reservation_id}/fork").json()["canvas_data"]
    assert set(booked["device_ids"]) == {lab.a.id, lab.b.id}, booked
    assert _device_ids(drawing) == set(booked["device_ids"]), drawing


def test_a_topology_saved_elsewhere_while_the_form_is_open_is_not_booked(pw_page, lab, cleanup):
    page = pw_page
    path = f"/cabling/topologies/{cleanup.topology(lab.name('topo'))}"
    nodes = [device_node("n-a", lab.a, 0, 0), device_node("n-b", lab.b, 400, 0)]

    def save(kept: list[dict]) -> None:
        revision = lab.api.call("GET", path).json()["revision"]
        body = {"canvas_data": {"nodes": kept, "edges": []}, "expected_revision": revision}
        lab.api.call("PUT", path, json=body)

    save(nodes)
    bookings = _bookings_sent(page)
    page.goto(f"{HOST_BASE_URL}/topology/{path.rsplit('/', 1)[1]}")
    wait_canvas_ready(page)
    page.get_by_role("button", name="Reserve Topology (2 devices)", exact=True).click()
    form = _dialog(page, "Create Reservation")
    expect(form).to_be_visible(timeout=WAIT_MS)

    # Accepted by the server as a booking of two devices, its drawing would hold one.
    save(nodes[:1])
    form.get_by_role("button", name="Create", exact=True).click()
    question = _dialog(page, QUESTION)
    expect(question).to_be_visible(timeout=WAIT_MS)
    expect(form).to_have_count(0)
    question.get_by_role("button", name="Save and reserve", exact=True).click()
    changed = _dialog(page, "Topology changed")
    expect(changed).to_be_visible(timeout=WAIT_MS)
    expect(page.locator("dialog[open]")).to_have_count(1, timeout=WAIT_MS)
    changed.get_by_role("button", name="Reload", exact=True).click()
    expect(page.get_by_role("button", name="Reserve Topology (1 device)")).to_be_visible(
        timeout=WAIT_MS
    )
    assert bookings == []


def _write_under_the_first_booking(page, write) -> list[dict]:
    """Holds the page's first booking, runs `write`, and lets it go; every booking the page
    sends is in the list returned, in order. The write is over before the server sees the
    booking, whatever the two take."""
    bodies: list[dict] = []

    def pass_on(route):
        if _is_booking(route.request):
            bodies.append(route.request.post_data_json)
            if len(bodies) == 1:
                write()
        route.continue_()

    page.route(lambda url: "/api/reservations" in url, pass_on)
    return bodies


@pytest.fixture
def open_form(pw_page, lab, cleanup):
    """A topology of two devices, the reservation form open on it, and the topology's path."""
    canvas = {
        "nodes": [device_node("n-a", lab.a, 0, 0), device_node("n-b", lab.b, 400, 0)],
        "edges": [],
    }
    topology_id = cleanup.topology(lab.name("topo"), canvas)
    pw_page.goto(f"{HOST_BASE_URL}/topology/{topology_id}")
    wait_canvas_ready(pw_page)
    pw_page.get_by_role("button", name="Reserve Topology (2 devices)", exact=True).click()
    form = _dialog(pw_page, "Create Reservation")
    expect(form).to_be_visible(timeout=WAIT_MS)
    start, end = pw_page.evaluate(NOW_AND_LATER_JS)
    form.locator("#res-start").fill(start)
    form.locator("#res-end").fill(end)
    return form, f"/cabling/topologies/{topology_id}"


def _live_reservations_of(lab, topology_path: str) -> list[str]:
    """Live reservations of the first device that refer to the topology."""
    rows = lab.api.call("GET", f"/reservations/?device_id={lab.a.id}&limit=100").json()["items"]
    return [r["id"] for r in rows if topology_path.endswith(str(r["topology_id"]))]


def test_a_topology_saved_while_the_booking_is_on_its_way_is_not_booked(pw_page, lab, open_form):
    form, path = open_form
    read = lab.api.call("GET", path).json()["revision"]
    one_device = {"nodes": [device_node("n-a", lab.a, 0, 0)], "edges": []}
    bodies = _write_under_the_first_booking(
        pw_page,
        lambda: lab.api.call(
            "PUT", path, json={"canvas_data": one_device, "expected_revision": read}
        ),
    )
    with pw_page.expect_response(lambda r: _is_booking(r.request), timeout=WAIT_MS) as refused:
        form.get_by_role("button", name="Create", exact=True).click()
    assert refused.value.status == 409, refused.value.text()
    assert refused.value.json()["detail"]["error"] == "topology_changed"

    expect(_dialog(pw_page, QUESTION)).to_be_visible(timeout=WAIT_MS)
    expect(form).to_have_count(0)
    assert [body["topology_revision"] for body in bodies] == [read]
    assert _live_reservations_of(lab, path) == []


def test_a_topology_renamed_while_the_booking_is_on_its_way_is_booked_once(
    pw_page, lab, cleanup, open_form
):
    form, path = open_form
    read = lab.api.call("GET", path).json()["revision"]
    renamed = {"name": lab.name("renamed"), "expected_revision": read}
    bodies = _write_under_the_first_booking(
        pw_page, lambda: lab.api.call("PUT", path, json=renamed)
    )
    with pw_page.expect_response(
        lambda r: _is_booking(r.request) and r.status == 201, timeout=WAIT_MS
    ) as created:
        form.get_by_role("button", name="Create", exact=True).click()
    reservation_id = created.value.json()["id"]
    cleanup.reservation_ids.append(reservation_id)

    expect(form).to_have_count(0, timeout=WAIT_MS)
    expect(_dialog(pw_page, QUESTION)).to_have_count(0)
    assert [body["topology_revision"] for body in bodies] == [read, read + 1]
    assert _live_reservations_of(lab, path) == [reservation_id]


def test_a_topology_deleted_while_the_booking_is_on_its_way_is_not_booked(
    pw_page, lab, cleanup, open_form
):
    form, path = open_form

    def delete():
        lab.api.call("DELETE", path)
        cleanup.topology_ids.remove(path.rsplit("/", 1)[1])

    bodies = _write_under_the_first_booking(pw_page, delete)
    with pw_page.expect_response(lambda r: _is_booking(r.request), timeout=WAIT_MS) as refused:
        form.get_by_role("button", name="Create", exact=True).click()
    assert refused.value.status == 409, refused.value.text()
    detail = refused.value.json()["detail"]
    assert detail["error"] == "topology_gone"

    said = "The topology was deleted after it was read, so nothing was booked"
    assert detail["message"] == said
    expect(pw_page.get_by_text(said, exact=True)).to_be_visible(timeout=WAIT_MS)
    expect(form).to_be_visible()
    expect(form.get_by_role("button", name="Create", exact=True)).to_be_enabled()
    assert len(bodies) == 1
    assert _live_reservations_of(lab, path) == []


def _register_user() -> tuple[str, str]:
    """A fresh role="user" account: its email and password."""
    name = f"e2e-reservesaved-{uuid.uuid4().hex[:8]}"
    account = {"email": f"{name}@example.com", "username": name, "password": f"{name}-pw1!"}
    with httpx.Client(verify=False, timeout=30.0) as client:
        resp = client.post(f"{HOST_BASE_URL}/api/auth/register", json=account)
    if resp.status_code == 409:
        pytest.skip("local registration disabled (AUTH_METHOD=ldap); cannot provision a user")
    assert resp.status_code == 201, resp.text
    return account["email"], account["password"]


def test_a_person_who_may_not_save_is_offered_a_clone_of_the_canvas_on_screen(
    pw_page, pw_contexts, lab, cleanup
):
    topology_id = cleanup.topology(
        lab.name("topo"),
        {
            "nodes": [device_node("n-a", lab.a, 0, 0), device_node("n-b", lab.b, 400, 0)],
            "edges": [],
        },
    )
    page = pw_contexts.new(ignore_https_errors=True).new_page()
    pw_login(page, *_register_user())
    bookings = _bookings_sent(page)
    page.goto(f"{HOST_BASE_URL}/topology/{topology_id}")
    wait_canvas_ready(page)
    page.locator('[data-id="n-b"]').click()
    page.keyboard.press("Delete")
    page.get_by_role("button", name="Reserve Topology (1 device)", exact=True).click()

    question = _dialog(page, "You cannot save this topology")
    expect(question).to_be_visible(timeout=WAIT_MS)
    expect(question.get_by_role("button", name=re.compile("save", re.IGNORECASE))).to_have_count(0)
    with page.expect_response(
        lambda r: r.request.method == "POST" and r.url.endswith(f"{topology_id}/clone"),
        timeout=WAIT_MS,
    ) as cloned:
        question.get_by_role("button", name="Clone topology", exact=True).click()
    assert cloned.value.status == 201, cloned.value.text()
    clone_id = cloned.value.json()["id"]
    cleanup.topology_ids.append(clone_id)

    page.wait_for_url(f"**/topology/{clone_id}", timeout=WAIT_MS)
    wait_canvas_ready(page)
    expect(page.locator(".react-flow__node")).to_have_count(1, timeout=WAIT_MS)
    canvas = lab.api.call("GET", f"/cabling/topologies/{clone_id}").json()["canvas_data"]
    assert _device_ids(canvas) == {lab.a.id}
    original = lab.api.call("GET", f"/cabling/topologies/{topology_id}").json()["canvas_data"]
    assert _device_ids(original) == {lab.a.id, lab.b.id}
    page.get_by_role("button", name="Reserve Topology (1 device)", exact=True).click()
    expect(_dialog(page, "Create Reservation")).to_be_visible(timeout=WAIT_MS)
    assert bookings == []
