"""Playwright e2e: live edit saves nothing of an AI proposal under review (issue #2228).

An AI proposal is drawn on the canvas as ghosts until Accept, Modify, or Reject. In
live edit the draft autosaves, and before #2228 the draft held the ghosts: after a
reload they stood on the canvas tagged `PROPOSED` with no bar to decide on them, and
Commit booked their devices (TOPO-UI-39, AI-UI-5).

Self-seeds through the API (`editor_lab.Lab`): two fresh devices, a topology holding
device A, and an ACTIVE reservation of A alone. Device B is there so the scripted
planner always has a free device to propose; the test does not depend on which device
it picks, and reads that from the generate answer the page received.

- The proposal lands on the live-edit canvas, and node A is then moved, an edit made
  during the review. The draft PUT that carries A's new position is the event the test
  waits for: neither it nor any draft PUT before it names a proposed device.
- After a reload the moved node is where it was left, and nothing is tagged
  `PROPOSED`; the live-edit bar is back.
- Commit sends the fork save, and the reservation read back through the API holds
  device A alone, as does the stored fork canvas.

That test skips on a stack with no AI provider; the deciding stacks run the scripted
mock.

The second test needs no AI. It stores what a Save during a review could leave before
the fix, a topology holding device A, device B marked as proposed, and a line drawn by
hand between the two, and books both, so the line is wired. Live edit then shows B as an
ordinary device, and a Commit with no edit leaves the reservation's devices, the draft's
devices and line, and the wiring rows as they were (TOPO-UI-40).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, pw_api, pw_login, pw_token
from .editor_checks import pointer_target, wait_canvas_ready
from .editor_lab import Cleanup, Lab, StackApi, device_node, line

pytestmark = pytest.mark.timeout(240)

WAIT_MS = 30_000
NODE_A = "n-a"

_LOCAL_INPUT_JS = """(iso) => {
  const d = new Date(iso);
  const pad = (n) => String(n).padStart(2, '0');
  return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()) +
    'T' + pad(d.getHours()) + ':' + pad(d.getMinutes());
}"""


def _device_ids(canvas: dict) -> list[str]:
    """The device ids a canvas names, in node order."""
    return [node["data"]["device"]["id"] for node in canvas["nodes"] if "device" in node["data"]]


def _position(canvas: dict, node_id: str) -> dict:
    return next(node["position"] for node in canvas["nodes"] if node["id"] == node_id)


@pytest.mark.seeded_skip_ok(
    "skips only on a stack with no AI provider; the gate, CI, and nightly stacks run "
    "the AI mock (issue #1408)"
)
def test_a_proposal_under_review_is_neither_in_the_draft_nor_in_a_commit(pw_page):
    page = pw_page
    pw_login(page)
    status = pw_api(page, "GET", "/ai/status", allow_errors=True)
    if status.status_code != 200 or not status.json().get("enabled"):
        pytest.skip("AI feature gate disabled; nothing to test here")
    token = pw_token(page)
    assert token, "no access token in localStorage after the sign-in"
    api = StackApi(token)
    lab = Lab(api, "ghosts")
    cleanup = Cleanup(api)
    try:
        lab.build(cables=0)
        topology_id = cleanup.topology(
            lab.name("topo"),
            {"nodes": [device_node(NODE_A, lab.a, 200, 340)], "edges": []},
        )
        rid = cleanup.reservation([lab.a.id], topology_id, lab.name("res"))
        assert lab.wait_active(rid) == "ACTIVE"

        page.goto(f"{HOST_BASE_URL}/topology/{topology_id}?reservationId={rid}")
        wait_canvas_ready(page)
        commit = page.get_by_role("button", name="Commit to reservation", exact=True)
        expect(commit).to_be_enabled(timeout=WAIT_MS)

        drafts: list[dict] = []

        def is_draft_put(request) -> bool:
            return request.method == "PUT" and request.url.endswith(
                f"/api/reservations/{rid}/fork/canvas"
            )

        page.on(
            "request",
            lambda r: drafts.append(r.post_data_json["canvas_data"]) if is_draft_put(r) else None,
        )

        # The proposal, for a window inside the reservation's, so A is never offered.
        page.get_by_role("button", name="Use AI", exact=True).click()
        dialog = page.locator("dialog[open]")
        expect(dialog).to_have_accessible_name("Generate topology with AI", timeout=WAIT_MS)
        dialog.locator("#ai-prompt").fill("one more device for this reservation")
        start = datetime.now(timezone.utc) + timedelta(minutes=5)
        for field, moment in (("start", start), ("end", start + timedelta(minutes=15))):
            dialog.locator(f"#ai-{field}").fill(page.evaluate(_LOCAL_INPUT_JS, moment.isoformat()))
        with page.expect_response(
            lambda r: r.url.endswith("/api/ai/generate") and r.request.method == "POST",
            timeout=WAIT_MS,
        ) as answer:
            dialog.get_by_role("button", name="Generate", exact=True).click()
        assert answer.value.status == 200, answer.value.text()
        proposed = {d["device"]["id"] for d in answer.value.json()["devices"]}
        assert proposed and lab.a.id not in proposed, proposed
        tags = page.locator(".react-flow__node").get_by_text("PROPOSED", exact=True)
        expect(tags).to_have_count(len(proposed), timeout=WAIT_MS)
        expect(page.get_by_role("button", name="Modify", exact=True)).to_be_visible()

        # An edit during the review: the draft PUT that carries it is what is awaited.
        before = _position(
            pw_api(page, "GET", f"/reservations/{rid}/fork").json()["canvas_data"], NODE_A
        )

        def carries_the_move(request) -> bool:
            return (
                is_draft_put(request)
                and _position(request.post_data_json["canvas_data"], NODE_A) != before
            )

        x, y = pointer_target(page.locator(f'[data-id="{NODE_A}"]'))
        with page.expect_response(lambda r: carries_the_move(r.request), timeout=WAIT_MS) as saved:
            page.mouse.move(x, y)
            page.mouse.down()
            page.mouse.move(x + 60, y + 40, steps=8)
            page.mouse.up()
        assert saved.value.status == 200, saved.value.text()
        moved = _position(saved.value.request.post_data_json["canvas_data"], NODE_A)
        assert drafts, "no draft PUT was recorded"
        assert [_device_ids(canvas) for canvas in drafts] == [[lab.a.id]] * len(drafts)

        # A page opened again shows the stored draft: the edit, and nothing proposed.
        page.reload()
        wait_canvas_ready(page)
        expect(page.locator(f'[data-id="{NODE_A}"]')).to_be_visible(timeout=WAIT_MS)
        expect(tags).to_have_count(0)
        expect(page.locator(".react-flow__node")).to_have_count(1)
        expect(commit).to_be_enabled(timeout=WAIT_MS)

        with page.expect_response(
            lambda r: (
                r.request.method == "POST" and r.url.endswith(f"/reservations/{rid}/fork/save")
            ),
            timeout=WAIT_MS,
        ) as committed:
            commit.click()
        assert committed.value.status == 200, committed.value.text()
        # The button reads its own label again once the whole commit has ended.
        expect(commit).to_be_enabled(timeout=WAIT_MS)
        assert pw_api(page, "GET", f"/reservations/{rid}").json()["device_ids"] == [lab.a.id]
        stored = pw_api(page, "GET", f"/reservations/{rid}/fork").json()["canvas_data"]
        assert _device_ids(stored) == [lab.a.id]
        assert _position(stored, NODE_A) == moved
    finally:
        try:
            cleanup.close()
        finally:
            lab.teardown()


def _wires(api: StackApi, rid: str) -> list[tuple]:
    """The fork's wiring rows, by id, with their ends; a released wire has none."""
    return sorted(
        (c["id"], c["device_a_id"], c["port_a"], c["device_b_id"], c["port_b"])
        for c in api.call("GET", f"/reservations/{rid}/fork").json()["connections"]
    )


def test_a_booked_device_stored_as_proposed_keeps_its_wire_through_a_commit(pw_page):
    page = pw_page
    pw_login(page)
    token = pw_token(page)
    assert token, "no access token in localStorage after the sign-in"
    api = StackApi(token)
    lab = Lab(api, "ghostwire")
    cleanup = Cleanup(api)
    try:
        lab.build(cables=1)
        marked = device_node("n-b", lab.b, 520, 340)
        marked["data"]["isProposal"] = True
        drawn = line(
            "e-drawn",
            (NODE_A, lab.a.ports[0], "right"),
            ("n-b", lab.b.ports[0], "left"),
            "L1",
        )
        topology_id = cleanup.topology(
            lab.name("topo"),
            {"nodes": [device_node(NODE_A, lab.a, 200, 340), marked], "edges": [drawn]},
        )
        booked = [lab.a.id, lab.b.id]
        rid = cleanup.reservation(booked, topology_id, lab.name("res"))
        assert lab.wait_active(rid) == "ACTIVE"
        wires = _wires(api, rid)
        assert len(wires) == 1, wires

        page.goto(f"{HOST_BASE_URL}/topology/{topology_id}?reservationId={rid}")
        wait_canvas_ready(page)
        commit = page.get_by_role("button", name="Commit to reservation", exact=True)
        # No device changes, so the fork save is the Commit's only request (TOPO-UIFORK-17).
        with page.expect_response(
            lambda r: (
                r.request.method == "POST" and r.url.endswith(f"/reservations/{rid}/fork/save")
            ),
            timeout=WAIT_MS,
        ) as saved:
            commit.click(timeout=WAIT_MS)
        assert saved.value.status == 200, saved.value.text()
        expect(commit).to_be_enabled(timeout=WAIT_MS)
        assert _wires(api, rid) == wires
        reservation = api.call("GET", f"/reservations/{rid}").json()
        assert sorted(reservation["device_ids"]) == sorted(booked)
        stored = api.call("GET", f"/reservations/{rid}/fork").json()["canvas_data"]
        assert _device_ids(stored) == booked
        assert [edge["id"] for edge in stored["edges"]] == ["e-drawn"]
        assert not any(node["data"].get("isProposal") for node in stored["nodes"])
        # Nothing was left out, so nothing says so, and B is drawn as an ordinary device.
        expect(page.get_by_text("Left off the canvas")).to_have_count(0)
        expect(page.locator(".react-flow__node")).to_have_count(2)
        expect(page.locator(".react-flow__node").get_by_text("PROPOSED")).to_have_count(0)
    finally:
        try:
            cleanup.close()
        finally:
            lab.teardown()
