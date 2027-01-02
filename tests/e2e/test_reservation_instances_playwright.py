"""Playwright e2e: the machines a reservation's dynamic requests made are in its running
topology, and stay booked whatever a person does on the canvas (issue #2652, RES-FORK-1,
RES-FORK-19, TOPO-INST-1, TOPO-INST-4).

Two instances of the hardware-free `drivers/mock_hypervisor` recipe are booked by clicks, in
each of the two ways there are: a dynamic template put on a canvas and Reserve Topology, and
New Reservation, which names no topology. Then, from the reservation's own dialog:

- Edit topology shows two nodes with the names of the two devices, apart from each other, and
  neither offers a port to draw a line from;
- one is moved and committed: both are still booked, and the place is stored;
- one is selected and deleted: it stays where it is, a toast names Edit Resources, and after
  a Commit both are still booked and both devices still exist;
- Clear canvas says that two stay, and leaves them.

After the reservation is cancelled, View as-built names both, whose devices are gone.
"""

from __future__ import annotations

import re
import time
from datetime import datetime, timedelta

import pytest
from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, pw_login, pw_token
from .editor_checks import pointer_target, wait_canvas_ready
from .editor_lab import Cleanup, Lab, StackApi
from .test_live_edit_older_canvas_playwright import _dynamic_template, _wait_until
from .test_live_edit_removal_playwright import _commit
from .test_version_view_writes_playwright import _is_draft_put, _move_node

pytestmark = pytest.mark.timeout(300)

WAIT_MS = 30_000


def _fill_times_and_create(page, purpose: str) -> None:
    now = datetime.now().replace(second=0, microsecond=0)
    page.fill("#res-start", now.strftime("%Y-%m-%dT%H:%M"))
    page.fill("#res-end", (now + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M"))
    page.fill("#res-purpose", purpose)


def _book_from_a_canvas(page, cleanup: Cleanup, lab: Lab, template: str, purpose: str):
    topology = cleanup.topology(lab.name("topo"))
    page.goto(f"{HOST_BASE_URL}/topology/{topology}")
    wait_canvas_ready(page)
    page.get_by_role("button", name=f"Add to canvas: {template}", exact=True).click()
    page.locator(".react-flow__node input[type=number]").fill("2")
    page.keyboard.press("Tab")
    page.get_by_role("button", name=re.compile("^Reserve Topology")).click()
    _fill_times_and_create(page, purpose)


def _book_from_new_reservation(page, cleanup: Cleanup, lab: Lab, template: str, purpose: str):
    page.goto(f"{HOST_BASE_URL}/reservations")
    page.get_by_role("button", name=re.compile("New Reservation")).first.click()
    _fill_times_and_create(page, purpose)
    page.get_by_role("button", name=re.compile("Add dynamic", re.I)).click()
    page.get_by_label("Dynamic template 1").select_option(label=template)
    page.get_by_label("Instance count 1").fill("2")


BOOK = {"a canvas": _book_from_a_canvas, "New Reservation": _book_from_new_reservation}


def _open_dialog(page, purpose: str) -> None:
    page.goto(f"{HOST_BASE_URL}/reservations")
    page.locator("tr", has_text=purpose).first.click()
    expect(page.locator("dialog[open]")).to_be_visible(timeout=WAIT_MS)


@pytest.mark.parametrize("way", BOOK)
def test_two_booked_instances_are_in_the_running_topology_and_stay_booked(pw_page, way):
    page = pw_page
    pw_login(page)
    token = pw_token(page)
    assert token, "no access token in localStorage after the sign-in"
    api = StackApi(token)
    lab = Lab(api, "instances")
    cleanup = Cleanup(api)
    made: list[str] = []
    try:
        template_id = _dynamic_template(lab, made)
        template = api.call("GET", f"/inventory/templates/{template_id}").json()["name"]
        purpose = lab.name("res")
        BOOK[way](page, cleanup, lab, template, purpose)
        with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/reservations/"),
            timeout=WAIT_MS,
        ) as booking:
            page.locator("dialog[open]").get_by_role("button", name="Create", exact=True).click()
        assert booking.value.status == 201, booking.value.text()
        rid = booking.value.json()["id"]
        cleanup.reservation_ids.append(rid)

        def reservation() -> dict:
            return api.call("GET", f"/reservations/{rid}").json()

        _wait_until(lambda: reservation()["status"] == "ACTIVE", "never became ACTIVE")
        booked = sorted(reservation()["device_ids"])
        assert len(booked) == 2
        assert bool(reservation()["topology_id"]) is (way == "a canvas")
        names = [api.call("GET", f"/inventory/devices/{d}").json()["name"] for d in booked]

        _open_dialog(page, purpose)
        page.get_by_role("button", name="Edit topology", exact=True).click()
        wait_canvas_ready(page)
        nodes = page.locator(".react-flow__node")
        expect(nodes).to_have_count(2, timeout=WAIT_MS)
        for name in names:
            expect(nodes.filter(has_text=name)).to_have_count(1)
        expect(nodes.filter(has_text="No ports")).to_have_count(2)
        expect(nodes.locator(".react-flow__handle.connectable")).to_have_count(0)
        boxes = [nodes.nth(i).bounding_box() for i in range(2)]
        assert boxes[0] and boxes[1]
        left, right = sorted(boxes, key=lambda box: box["x"])
        assert left["x"] + left["width"] < right["x"], boxes

        # Moved and committed: both stay booked, and the place is the stored one.
        first = nodes.filter(has_text=names[0])
        node_id = first.get_attribute("data-id")
        with page.expect_response(_is_draft_put, timeout=WAIT_MS) as stored:
            _move_node(page, node_id, 0, 90)
        assert stored.value.status == 200, stored.value.text()
        sent = stored.value.request.post_data_json["canvas_data"]["nodes"]
        assert _commit(page, rid)[1] == []
        assert sorted(reservation()["device_ids"]) == booked
        canvas = api.call("GET", f"/reservations/{rid}/fork").json()["canvas_data"]
        assert {n["id"]: n["position"] for n in canvas["nodes"]} == {
            n["id"]: n["position"] for n in sent
        }

        # Deleted: it stays where it is, and says why.
        page.mouse.click(*pointer_target(first))
        expect(first).to_have_class(re.compile(r"\bselected\b"))
        page.keyboard.press("Delete")
        toast = page.get_by_text("only Edit Resources on the reservation gives it up")
        expect(toast).to_be_visible(timeout=WAIT_MS)
        expect(nodes).to_have_count(2)
        assert _commit(page, rid)[1] == []

        page.get_by_role("button", name="Clear canvas", exact=True).click()
        dialog = page.locator("dialog[open]")
        expect(dialog).to_contain_text("2 dynamic instances stay")
        dialog.get_by_role("button", name="Clear", exact=True).click()
        expect(nodes).to_have_count(2)
        assert _commit(page, rid)[1] == []

        # Time for a machine that was let go to be destroyed.
        time.sleep(5)
        assert sorted(reservation()["device_ids"]) == booked
        for device_id in booked:
            device = api.call("GET", f"/inventory/devices/{device_id}").json()
            assert device["status"] == "RESERVED"

        assert api.delete(f"/reservations/{rid}") is None
        _wait_until(
            lambda: (
                not any(
                    item["id"] in booked
                    for item in api.call(
                        "POST", "/inventory/devices/batch", json={"device_ids": booked}
                    ).json()["items"]
                )
            ),
            "the instances' devices were not deleted",
        )
        _open_dialog(page, purpose)
        page.get_by_role("button", name="View as-built", exact=True).click()
        expect(nodes).to_have_count(2, timeout=WAIT_MS)
        for name in names:
            expect(nodes.filter(has_text=name)).to_have_count(1)
    finally:
        try:
            cleanup.close()
        finally:
            refusals = [refusal for path in reversed(made) if (refusal := api.delete(path))]
            assert refusals == [], refusals
