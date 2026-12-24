"""Playwright e2e: which devices a live-edit Commit takes off (issues #2240, #2320).

Before #2240 the Commit stored the canvas without the device, and then the change of the
reservation's devices was refused, because the topology it was booked from still draws
the device: the wire was gone, the device stayed booked, and every retry was refused the
same way (RES-PATCH-8, TOPO-UIFORK-2).

Self-seeds through the API (`editor_lab.Lab`): two fresh devices joined by one cable, a
topology that draws both with a line, and an ACTIVE reservation of both. In live edit
device B is selected and deleted with the keyboard, then the canvas is committed. The
Commit's last request is the PATCH that sets the reservation's devices, so its answer is
the event the test waits for. One toast says the canvas was saved and no error toast
shows; read back through the API the reservation holds device A alone, no wire is left,
B is AVAILABLE, and the topology is unchanged.

The second test is the other direction (issue #2320, TOPO-UIFORK-17): a booked device
the canvas never drew stays. The reservation is of device A alone, and B is added to it
by the PATCH Edit Resources sends. A Commit with nothing changed sends no PATCH and
leaves both devices booked; then B is put on the canvas and committed, deleted and
committed again, and only then does it leave.
"""

from __future__ import annotations

import re

import pytest
from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, pw_login, pw_token
from .editor_checks import pointer_target, wait_canvas_ready
from .editor_lab import Cleanup, Lab, StackApi, device_node, line

pytestmark = pytest.mark.timeout(240)

WAIT_MS = 30_000


def _commit(page, rid: str) -> tuple[int, list[list[str]]]:
    """Commits and waits until the whole Commit has ended: the version it saved, and the
    device set of each PATCH it sent."""
    commit = page.get_by_role("button", name="Commit to reservation", exact=True)
    expect(commit).to_be_enabled(timeout=WAIT_MS)
    patches: list[list[str]] = []

    def note(request) -> None:
        if request.method == "PATCH" and request.url.endswith(f"/reservations/{rid}"):
            patches.append(request.post_data_json["device_ids"])

    page.on("request", note)
    try:
        with page.expect_response(
            lambda r: (
                r.request.method == "POST" and r.url.endswith(f"/reservations/{rid}/fork/save")
            ),
            timeout=WAIT_MS,
        ) as saved:
            commit.click(timeout=WAIT_MS)
        assert saved.value.status == 200, saved.value.text()
        # The button reads its own label again once the last request has answered.
        expect(commit).to_be_enabled(timeout=WAIT_MS)
    finally:
        page.remove_listener("request", note)
    return saved.value.json()["version_number"], patches


def test_a_booked_device_the_canvas_never_drew_stays_through_a_commit(pw_page):
    page = pw_page
    pw_login(page)
    token = pw_token(page)
    assert token, "no access token in localStorage after the sign-in"
    api = StackApi(token)
    lab = Lab(api, "undrawn")
    cleanup = Cleanup(api)
    try:
        lab.build(cables=0)
        topology_id = cleanup.topology(
            lab.name("topo"), {"nodes": [device_node("n-a", lab.a, 200, 340)], "edges": []}
        )
        rid = cleanup.reservation([lab.a.id], topology_id, lab.name("res"))
        assert lab.wait_active(rid) == "ACTIVE"
        both = {lab.a.id, lab.b.id}

        def booked() -> set[str]:
            return set(api.call("GET", f"/reservations/{rid}").json()["device_ids"])

        api.call("GET", f"/reservations/{rid}/fork")
        api.call("PATCH", f"/reservations/{rid}", json={"device_ids": sorted(both)})
        assert booked() == both

        page.goto(f"{HOST_BASE_URL}/topology/{topology_id}?reservationId={rid}")
        wait_canvas_ready(page)
        nodes = page.locator(".react-flow__node")
        expect(nodes).to_have_count(1)

        version, patches = _commit(page, rid)
        assert patches == []
        expect(page.get_by_text(f"Fork saved as v{version}", exact=True)).to_be_visible(
            timeout=WAIT_MS
        )
        assert booked() == both
        assert api.call("GET", f"/inventory/devices/{lab.b.id}").json()["status"] == "RESERVED"

        # Put on the canvas through the stored draft, then committed: still no change.
        api.call(
            "PUT",
            f"/reservations/{rid}/fork/canvas",
            json={
                "canvas_data": {
                    "nodes": [
                        device_node("n-a", lab.a, 200, 340),
                        device_node("n-b", lab.b, 520, 340),
                    ],
                    "edges": [],
                }
            },
        )
        page.reload()
        wait_canvas_ready(page)
        expect(nodes).to_have_count(2)
        assert _commit(page, rid)[1] == []
        assert booked() == both

        # Taken off the canvas by the person: now it leaves.
        node_b = page.locator('.react-flow__node[data-id="n-b"]')
        page.mouse.click(*pointer_target(node_b))
        expect(node_b).to_have_class(re.compile(r"\bselected\b"))
        page.keyboard.press("Delete")
        expect(nodes).to_have_count(1)
        assert _commit(page, rid)[1] == [[lab.a.id]]
        assert booked() == {lab.a.id}
        assert api.call("GET", f"/inventory/devices/{lab.b.id}").json()["status"] == "AVAILABLE"
    finally:
        try:
            cleanup.close()
        finally:
            lab.teardown()


def test_a_device_the_topology_draws_leaves_the_reservation_in_one_commit(pw_page):
    page = pw_page
    pw_login(page)
    token = pw_token(page)
    assert token, "no access token in localStorage after the sign-in"
    api = StackApi(token)
    lab = Lab(api, "removal")
    cleanup = Cleanup(api)
    try:
        lab.build(cables=1)
        drawn = line(
            "e-ab", ("n-a", lab.a.ports[0], "right"), ("n-b", lab.b.ports[0], "left"), "L1"
        )
        topology_id = cleanup.topology(
            lab.name("topo"),
            {
                "nodes": [
                    device_node("n-a", lab.a, 200, 340),
                    device_node("n-b", lab.b, 520, 340),
                ],
                "edges": [drawn],
            },
        )
        before = api.call("GET", f"/cabling/topologies/{topology_id}").json()
        rid = cleanup.reservation([lab.a.id, lab.b.id], topology_id, lab.name("res"))
        assert lab.wait_active(rid) == "ACTIVE"
        assert len(api.call("GET", f"/reservations/{rid}/fork").json()["connections"]) == 1

        page.goto(f"{HOST_BASE_URL}/topology/{topology_id}?reservationId={rid}")
        wait_canvas_ready(page)
        nodes = page.locator(".react-flow__node")
        expect(nodes).to_have_count(2)
        node_b = page.locator('.react-flow__node[data-id="n-b"]')
        page.mouse.click(*pointer_target(node_b))
        expect(node_b).to_have_class(re.compile(r"\bselected\b"))
        page.keyboard.press("Delete")
        expect(nodes).to_have_count(1)

        commit = page.get_by_role("button", name="Commit to reservation", exact=True)
        with page.expect_response(
            lambda r: r.request.method == "PATCH" and r.url.endswith(f"/reservations/{rid}"),
            timeout=WAIT_MS,
        ) as settled:
            commit.click(timeout=WAIT_MS)
        assert settled.value.status == 200, settled.value.text()

        expect(page.get_by_text("Fork saved as v2", exact=True)).to_be_visible(timeout=WAIT_MS)
        expect(commit).to_be_enabled(timeout=WAIT_MS)
        expect(page.get_by_text("still on the reservation")).to_have_count(0)

        reservation = api.call("GET", f"/reservations/{rid}").json()
        assert reservation["device_ids"] == [lab.a.id]
        fork = api.call("GET", f"/reservations/{rid}/fork").json()
        assert fork["connections"] == []
        assert api.call("GET", f"/inventory/devices/{lab.b.id}").json()["status"] == "AVAILABLE"
        after = api.call("GET", f"/cabling/topologies/{topology_id}").json()
        assert after["canvas_data"] == before["canvas_data"]
    finally:
        try:
            cleanup.close()
        finally:
            lab.teardown()
