"""Playwright smoke pass: the topology editor's core journeys (issue #1303).

On 2026-11-28 one frontend PR (#1618) merged green and broke three e2e tests
that only full-stack runs found hours later: an asserted badge color the PR
had changed, a click on a bundle badge that landed under the live-edit bar
once the toolbar grew, and a keyboard journey that assumed where the second
added device lands. Page-load checks catch none of these, so this module puts
the editor's core journeys into the smoke pass that ci.yml's `integration`
job runs on every PR (marker `smoke`, `make test-smoke`). The keyboard-only
journey is `tests/e2e/test_topology_keyboard_building_playwright.py`, also
marked `smoke`.

One browser context and ONE admin sign-in serve the module, as in
`tests/e2e/test_smoke_playwright.py` (every stack suite shares one login
allowance, IAM-LOGIN-7); each test opens a fresh 1280x720 page in it. The
first test that needs the stack signs in and builds the module's `Lab`
(`tests/e2e/editor_lab.py`: a driver, two templates, devices `a` and `b` with
three ports each, and cables joining port 1 to port 1 and port 2 to port 2);
when either fails, that test fails with the error and every later test skips
naming it. Each journey runs under a `JourneyWatch`
(`tests/e2e/editor_checks.py`), so a console error, an uncaught exception, or
a failed or 4xx/5xx same-origin request at any step fails it, and acts only
once the canvas is ready (`wait_canvas_ready`, TOPO-UI-13). No test waits on
a timer; the one poll is the API read of a reservation until it is ACTIVE.

Nothing here asserts a layout the product does not promise: no direction, no
pixel position but the drop point TOPO-UI-4 promises, no free slot. Every
assertion names the rule it pins. Label colors are judged by the 4.5:1
contrast TOPO-UI-19 promises, measured from the computed styles, never by a
color copied from the product.

Budgets (each test's timeout marker; the time measured on the CI stack in
run 46224403113 in brackets): pointer build 60 s [1.9 s, the lab build
included], reopen 45 s [0.3 s], bundle 45 s [0.4 s], live edit 90 s [0.6 s;
a booking that starts now is ACTIVE once its POST succeeds, RES-CREATE-14, so
the poll reads ACTIVE at once]; the module teardown waits at most 6 s for the
cancelled reservation's devices.

Cleanup: each test's topologies and reservations go in its `cleanup`
(reservations cancelled first, then topologies deleted, checked); the pointer
build's topology is kept for the reopen test and removed at the module's end
before the lab, whose teardown deletes cables before devices through the
checked helpers. When the pointer build saved nothing, the reopen test saves
its own copy of that canvas through the API, in its own `cleanup`. A run
leaves one CANCELLED reservation row.
"""

from __future__ import annotations

import math
import re

import pytest
from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, pw_click_for_response, pw_login, pw_token, pw_tracked_page
from .editor_checks import (
    JourneyWatch,
    boxes_intersect,
    contrast_problems,
    drag_to_canvas,
    drop_point_beside,
    floating_box,
    flow_position,
    pointer_drag,
    wait_canvas_ready,
)
from .editor_lab import Cleanup, Lab, StackApi, device_node, line

pytestmark = [pytest.mark.smoke, pytest.mark.timeout(120)]

VIEWPORT = {"width": 1280, "height": 720}
WAIT_MS = 15_000
# A drop lands exactly at the pointer (TOPO-UI-4). Chromium delivers integer
# drag coordinates; expected is taken at the floored point. What is left, in
# canvas units, is the rounding of the computed transform `flow_position`
# reads (about six significant digits; at most 0.002 on a React Flow 13.0.3
# stand-in at three window sizes).
DROP_TOLERANCE = 0.05
# A drawn line is longer than this, in canvas units (the path's own
# coordinates). The reopen canvas's line spans at least the gap between its
# nodes: 80 screen px at zoom 2 or less for the pointer journey's, so 40 or
# more, and about 184 for `_saved_line_canvas`'s (nodes 216 wide in CI).
MIN_LINE_LENGTH = 10
# The first drop lands at least this far right of the equipment panel.
PANEL_CLEARANCE_PX = 40
# The lab's two cables join port index 0 to 0 and 1 to 1 of devices a and b.
LAB_CABLES = 2


class EditorSession:
    """The module's one context, its one admin sign-in, and its one lab."""

    def __init__(self, context) -> None:
        self.context = context
        self.failed_in: str | None = None
        self.lab: Lab | None = None
        self.held: Cleanup | None = None
        # The pointer build's topology id and its saved line, for the reopen test.
        self.saved: tuple[str, dict] | None = None

    def begin(self, page, nodeid: str) -> Lab:
        """Sign in and build the lab once; after a failure, skip every later caller."""
        if self.lab is not None and self.held is not None:
            return self.lab
        if self.failed_in is not None:
            pytest.skip(
                f"not run: the admin sign-in or the lab build failed in {self.failed_in}, "
                "which reports the failure once for the module"
            )
        try:
            pw_login(page)
            token = pw_token(page)
            assert token, "no access token in localStorage after the sign-in"
            # Leave the topologies page the sign-in landed on before any watch
            # is attached, so its loads are not aborted inside a journey.
            page.goto("about:blank")
            self.lab = Lab(StackApi(token), "ed")
            self.lab.build(cables=LAB_CABLES)
            self.held = Cleanup(self.lab.api)
        except Exception:
            self.failed_in = nodeid
            raise
        return self.lab

    def close(self) -> None:
        """The held topologies first (they name the lab's devices), then the lab."""
        failures = []
        steps = [self.held.close if self.held else None, self.lab.teardown if self.lab else None]
        for step in steps:
            if step is None:
                continue
            try:
                step()
            except Exception as exc:
                failures.append(f"{type(exc).__name__}: {exc}")
        if failures:
            raise AssertionError("; ".join(failures))


@pytest.fixture(scope="module")
def editor_session(pw_browser):
    context = pw_browser.new_context(ignore_https_errors=True, viewport=VIEWPORT)
    session = EditorSession(context)
    try:
        yield session
    finally:
        try:
            session.close()
        finally:
            context.close()


@pytest.fixture
def pw_page(editor_session):
    """A fresh page in the module's context, named pw_page so the e2e failure
    hook finds it (tests/e2e/conftest.py)."""
    with pw_tracked_page(editor_session.context) as page:
        yield page


@pytest.fixture
def lab(pw_page, editor_session, request) -> Lab:
    return editor_session.begin(pw_page, request.node.nodeid)


@pytest.fixture
def cleanup(lab):
    held = Cleanup(lab.api)
    try:
        yield held
    finally:
        held.close()


def _device_group(page, device):
    # TOPO-UI-17: each rendered device node is named `Device <name>`.
    return page.get_by_role("group", name=f"Device {device.name}", exact=True)


def _palette_card(page, device):
    return page.locator("div[draggable='true']").filter(
        has=page.get_by_text(device.name, exact=True)
    )


def _open(page, path: str) -> None:
    page.goto(f"{HOST_BASE_URL}{path}")
    wait_canvas_ready(page)


def _draw_line(page, source_id: str, source_side: str, target_id: str, target_side: str):
    """Drag with the pointer from one node's handle to another's; fails first,
    naming the element on top, when something covers either handle."""
    source = page.locator(f'[data-id="{source_id}"] .react-flow__handle-{source_side}')
    target = page.locator(f'[data-id="{target_id}"] .react-flow__handle-{target_side}')
    pointer_drag(page, source, target)


def _save(page, topology_id: str) -> None:
    """Press Save, wait for its PUT, then for the editor's own confirmation,
    so what the page does after the save also happens inside the journey's
    watch (TOPO-UI-7)."""
    pw_click_for_response(
        page,
        page.get_by_role("button", name="Save", exact=True),
        "PUT",
        f"/cabling/topologies/{topology_id}",
    )
    expect(page.get_by_text("Topology saved", exact=True)).to_be_visible(timeout=WAIT_MS)


def _edge_label(page, port_label: str):
    """The label block of the one line whose port pair reads `port_label`."""
    return page.locator(".react-flow__edgelabel-renderer > div").filter(
        has=page.get_by_text(port_label, exact=True)
    )


def _open_bundle(page, count: int):
    """Open the `<count> connections` badge from the keyboard; its label block.

    Focus and Enter, not a click: the badge sits where the lines' arc puts it,
    which can be under a floating bar (the live-edit bar on a short canvas,
    #1618's second failure) or the equipment panel, where a pointer click is
    intercepted. A focused button opened by Enter works in every layout and is
    the keyboard path the badge must offer (WCAG 2.1.1).
    """
    badge = page.get_by_role("button", name=f"{count} connections", exact=True)
    expect(badge).to_have_count(1, timeout=WAIT_MS)
    badge.focus()
    page.keyboard.press("Enter")
    return page.locator(".react-flow__edgelabel-renderer > div").filter(has=badge)


def _two_line_canvas(lab: Lab) -> dict:
    """Devices a and b with two lines, one each way (an unordered pair), on
    the lab's two cabled port pairs."""
    a, b = lab.a, lab.b
    return {
        "nodes": [device_node("n-a", a, 100, 150), device_node("n-b", b, 500, 150)],
        "edges": [
            line("e-1", ("n-a", a.ports[0], "right"), ("n-b", b.ports[0], "left"), "L1"),
            line("e-2", ("n-b", b.ports[1], "left"), ("n-a", a.ports[1], "right"), "L2"),
        ],
    }


def _assert_bundle_lists(container, lines: list[tuple[dict, dict, str]]) -> None:
    """The opened bundle lists every member with its layer and a remove control."""
    for source_port, target_port, layer in lines:
        text = f"{source_port['name']} to {target_port['name']}"
        # TOPO-WIRE-6: the bundle stands for every member, each listed.
        expect(container.get_by_text(text, exact=True)).to_be_visible(timeout=WAIT_MS)
        # TOPO-WIRE-7: per-member delete on an editable canvas.
        expect(container.get_by_role("button", name=f"Remove {text}", exact=True)).to_be_visible()
    pills = [layer for _, _, layer in lines]
    for layer in sorted(set(pills)):
        expect(container.get_by_text(layer, exact=True)).to_have_count(pills.count(layer))


@pytest.mark.timeout(60)
def test_build_and_save_a_topology_by_pointer(pw_page, lab, editor_session):
    """Drag two devices from the equipment browser, wire them, save, read back."""
    a, b = lab.a, lab.b
    port_a, port_b = a.ports[0], b.ports[0]
    topology_id = editor_session.held.topology(lab.name("pointer"))

    with JourneyWatch(pw_page, HOST_BASE_URL):
        _open(pw_page, f"/topology/{topology_id}")
        # TOPO-UI-13: a topology just created opens empty.
        expect(pw_page.locator(".react-flow__node")).to_have_count(0)
        layer_l1 = pw_page.get_by_role("button", name=re.compile(r"^L1: "))
        layer_l1.click()
        expect(layer_l1).to_have_attribute("aria-pressed", "true")

        pane = pw_page.locator(".react-flow__pane")
        expected: dict[str, dict] = {}
        for device in (a, b):
            # The pane is read again for each drop: anything that moves it
            # once the first node is on the canvas (a toolbar note wrapping, a
            # banner) must not shift the expected drop point.
            box = pane.bounding_box()
            assert box, "the canvas pane has no box"
            if device is a:
                # Clear of the equipment panel, whatever its width, and above
                # the minimap.
                panel = floating_box(pw_page.locator("#eq-search"))
                panel_right = panel["x"] + panel["width"] - box["x"]
                x = max(box["width"] * 0.35, panel_right + PANEL_CLEARANCE_PX)
                y = box["height"] * 0.3
            else:
                # The canvas fits its view when the first node appears on an
                # empty canvas, zoomed in as far as it goes around that node,
                # so a fixed offset from the first drop can land the second
                # device on top of the first and over its handle (#1303's
                # first CI run). Drop it beside the first, clear of it, after
                # zooming out as a user would until there is room.
                x, y = drop_point_beside(pw_page, _device_group(pw_page, a), pane)
            pw_page.locator("#eq-search").fill(device.name)
            card = _palette_card(pw_page, device)
            expect(card).to_have_count(1, timeout=WAIT_MS)
            # drag_to aims at the pane's box as it is now; so does the expectation.
            box = pane.bounding_box()
            assert box, "the canvas pane has no box"
            expected[device.id] = flow_position(
                pw_page, math.floor(box["x"] + x), math.floor(box["y"] + y)
            )
            drag_to_canvas(card, pane, x, y)
            expect(_device_group(pw_page, device)).to_be_visible(timeout=WAIT_MS)
            # TOPO-UI-3: a device on the canvas leaves the palette.
            expect(card).to_have_count(0, timeout=WAIT_MS)
        node_of = {d.id: _device_group(pw_page, d).get_attribute("data-id") for d in (a, b)}

        # TOPO-WIRE-1: drawing a line between two devices opens the wiring dialog.
        _draw_line(pw_page, node_of[a.id], "right", node_of[b.id], "left")
        dialog = pw_page.locator("dialog[open]")
        expect(dialog).to_have_accessible_name(
            re.compile(
                rf"^Wire ({re.escape(a.name)} to {re.escape(b.name)}|"
                rf"{re.escape(b.name)} to {re.escape(a.name)})$"
            ),
            timeout=WAIT_MS,
        )
        for port in (port_a, port_b):
            row = dialog.locator(f'[data-testid="port-row-{port["id"]}"]')
            # TOPO-WIRE-4: a port joins the tab order once the cabling query answered.
            expect(row).to_have_attribute("tabindex", "0", timeout=WAIT_MS)
            row.click()
        dialog.get_by_role("button", name="Add 1 connection", exact=True).click()
        expect(pw_page.locator("dialog[open]")).to_have_count(0, timeout=WAIT_MS)
        expect(pw_page.locator(".react-flow__edge")).to_have_count(1, timeout=WAIT_MS)

        _save(pw_page, topology_id)

    canvas = lab.api.call("GET", f"/cabling/topologies/{topology_id}").json()["canvas_data"]
    nodes = [n for n in canvas["nodes"] if n.get("type") == "deviceNode"]
    assert len(nodes) == len(canvas["nodes"]) == 2, canvas["nodes"]
    device_of = {n["id"]: n["data"]["device"]["id"] for n in nodes}
    assert set(device_of.values()) == {a.id, b.id}, nodes
    for node in nodes:
        # TOPO-UI-4: a drop places its node exactly at the pointer.
        want = expected[device_of[node["id"]]]
        got = node["position"]
        assert abs(got["x"] - want["x"]) <= DROP_TOLERANCE, (got, want)
        assert abs(got["y"] - want["y"]) <= DROP_TOLERANCE, (got, want)
    assert len(canvas["edges"]) == 1, canvas["edges"]
    edge = canvas["edges"][0]
    data = edge["data"]
    ends = {
        device_of[edge["source"]]: (data["source_port_id"], data["source_port_name"]),
        device_of[edge["target"]]: (data["target_port_id"], data["target_port_name"]),
    }
    # TOPO-WIRE-2: the line carries its ports, its layer, and its cabled flag.
    assert ends == {
        a.id: (port_a["id"], port_a["name"]),
        b.id: (port_b["id"], port_b["name"]),
    }, edge
    assert data["layer"] == "L1", edge
    # TOPO-WIRE-3: both ports are cabled (the lab's first cable joins them).
    assert data["portsCabled"] is True, edge
    editor_session.saved = (topology_id, edge)


def _saved_line_canvas(lab: Lab) -> tuple[dict, dict]:
    """The devices and the line the pointer journey saves, at fixed positions:
    devices a and b and one L1 line on the lab's first cable, both ports
    cabled (TOPO-WIRE-3). Returns the canvas and its line."""
    edge = line("e-1", ("n-a", lab.a.ports[0], "right"), ("n-b", lab.b.ports[0], "left"), "L1")
    edge["data"]["portsCabled"] = True
    nodes = [device_node("n-a", lab.a, 100, 150), device_node("n-b", lab.b, 500, 150)]
    return {"nodes": nodes, "edges": [edge]}, edge


@pytest.mark.timeout(45)
def test_reopen_shows_the_saved_canvas_with_readable_labels(pw_page, lab, editor_session, cleanup):
    """A fresh page loads a saved topology: its nodes, its line, its labels.

    It reopens the topology `test_build_and_save_a_topology_by_pointer` saved
    when that journey got as far as its read-back. When it did not (it failed,
    or this test runs alone), this test first saves a topology with the same
    devices and the same line through the API (`_saved_line_canvas`) instead
    of skipping: the pointer journey reports its own failure once, and a skip
    would fail the smoke step a second time while hiding what a reopen shows.
    Only the source of the topology differs; the checks below are the same.
    """
    if editor_session.saved is not None:
        topology_id, edge = editor_session.saved
    else:
        canvas, edge = _saved_line_canvas(lab)
        topology_id = cleanup.topology(lab.name("reopen"), canvas)

    with JourneyWatch(pw_page, HOST_BASE_URL):
        _open(pw_page, f"/topology/{topology_id}")
        # TOPO-UI-1 and TOPO-UI-13: the canvas shown is this topology's own,
        # each node hydrated from inventory.
        for device in (lab.a, lab.b):
            expect(_device_group(pw_page, device)).to_be_visible(timeout=WAIT_MS)
        expect(pw_page.locator(".react-flow__node")).to_have_count(2)
        expect(pw_page.locator(".react-flow__edge")).to_have_count(1)
        # The line is drawn: a path with no NaN in it and a real length.
        path = pw_page.locator(".react-flow__edge-path").first
        drawn = path.get_attribute("d")
        assert drawn and "NaN" not in drawn, drawn
        length = path.evaluate("(p) => p.getTotalLength()")
        assert length > MIN_LINE_LENGTH, (drawn, length)
        # The saved positions are far apart, so the nodes do not stack.
        box_a, box_b = (_device_group(pw_page, d).bounding_box() for d in (lab.a, lab.b))
        assert box_a and box_b, "a device node has no box"
        assert not boxes_intersect(box_a, box_b), (box_a, box_b)
        port_label = f"{edge['data']['source_port_name']} - {edge['data']['target_port_name']}"
        label = _edge_label(pw_page, port_label)
        expect(label).to_have_count(1, timeout=WAIT_MS)
        expect(label.get_by_text("L1", exact=True)).to_be_visible()
        # TOPO-UI-6: a line whose devices a path joins is green with its hop count.
        expect(label.get_by_text(re.compile(r"^\d+ hops$"))).to_be_visible(timeout=WAIT_MS)
        # TOPO-UI-19: every label text meets 4.5:1 against its background:
        # the layer badge, the port pair, and the status, three texts.
        problems = contrast_problems(label, min_texts=3)
        assert not problems, problems


@pytest.mark.timeout(45)
def test_a_bundle_opens_from_the_keyboard_and_lists_its_lines(pw_page, lab, cleanup):
    """Three lines between one pair render as one badge that opens and lists them.

    The third line is on port 3 of each device, which no cable joins, saved as
    the wiring dialog saves such a line (`portsCabled` false, TOPO-WIRE-3): it
    reads `uncabled port` and turns the badge red (TOPO-UI-6), so the red label
    tones are rendered and measured here, not only the valid ones.
    """
    a, b = lab.a, lab.b
    canvas = _two_line_canvas(lab)
    uncabled = line("e-3", ("n-a", a.ports[2], "right"), ("n-b", b.ports[2], "left"), "L3")
    uncabled["data"]["portsCabled"] = False
    canvas["edges"].append(uncabled)
    topology_id = cleanup.topology(lab.name("bundle"), canvas)

    with JourneyWatch(pw_page, HOST_BASE_URL):
        _open(pw_page, f"/topology/{topology_id}")
        expect(_device_group(pw_page, a)).to_be_visible(timeout=WAIT_MS)
        # TOPO-WIRE-6: the lines of one unordered device pair draw as one line.
        expect(pw_page.locator(".react-flow__edge")).to_have_count(1, timeout=WAIT_MS)
        container = _open_bundle(pw_page, 3)
        _assert_bundle_lists(
            container,
            [
                (a.ports[0], b.ports[0], "L1"),
                (b.ports[1], a.ports[1], "L2"),
                (a.ports[2], b.ports[2], "L3"),
            ],
        )
        # Each member's status line renders once pathfind has answered
        # (TOPO-UI-6); wait for all three, so every one is measured below.
        hops = container.get_by_text(re.compile(r"^\d+ hops$"))
        expect(hops).to_have_count(2, timeout=WAIT_MS)
        expect(container.get_by_text("uncabled port", exact=True)).to_have_count(1)
        # TOPO-UI-19: the badge and every listed text meet 4.5:1, in a bundle
        # too: the badge's count and word, and each member's port pair, layer
        # pill, and status, eleven texts.
        problems = contrast_problems(container, min_texts=11)
        assert not problems, problems
        _save(pw_page, topology_id)

    # TOPO-WIRE-6: bundling is render-only; the saved canvas keeps every line.
    saved = lab.api.call("GET", f"/cabling/topologies/{topology_id}").json()["canvas_data"]
    assert sorted(e["id"] for e in saved["edges"]) == ["e-1", "e-2", "e-3"], saved["edges"]


@pytest.mark.timeout(90)
def test_the_live_edit_canvas_opens_on_the_fork(pw_page, lab, cleanup):
    """A live reservation's editor shows its banner and the fork, and offers Commit."""
    a, b = lab.a, lab.b
    parent = {"nodes": [device_node("n-a", a, 100, 150), device_node("n-b", b, 500, 150)]}
    parent["edges"] = []
    topology_id = cleanup.topology(lab.name("fork"), parent)
    purpose = f"e2e smoke live edit {lab.suffix}"
    reservation_id = cleanup.reservation([a.id, b.id], topology_id, purpose)
    status = lab.wait_active(reservation_id)
    assert status == "ACTIVE", f"the reservation never reached ACTIVE (last status: {status})"
    # The fork's draft gains two lines the parent does not have, so a canvas
    # showing them can only be the fork's.
    lab.api.call(
        "PUT",
        f"/reservations/{reservation_id}/fork/canvas",
        json={"canvas_data": _two_line_canvas(lab)},
    )

    with JourneyWatch(pw_page, HOST_BASE_URL):
        _open(pw_page, f"/topology/{topology_id}?reservationId={reservation_id}")
        expect(pw_page.get_by_text("EDITING LIVE RESERVATION", exact=True)).to_be_visible()
        # TOPO-UIFORK-11: the header's purpose comes from the reservation read by id.
        expect(pw_page.get_by_text(f"Editing reservation ({purpose})", exact=True)).to_be_visible(
            timeout=WAIT_MS
        )
        # TOPO-UIFORK-1: live edit loads the fork's canvas, never the parent's.
        for device in (a, b):
            expect(_device_group(pw_page, device)).to_be_visible(timeout=WAIT_MS)
        expect(pw_page.locator(".react-flow__edge")).to_have_count(1, timeout=WAIT_MS)
        container = _open_bundle(pw_page, 2)
        _assert_bundle_lists(
            container, [(a.ports[0], b.ports[0], "L1"), (b.ports[1], a.ports[1], "L2")]
        )
        # TOPO-UIFORK-1 and TOPO-UIFORK-11: Commit opens once the fork and the
        # reservation have loaded. TOPO-UIFORK-2 would block it while a line
        # failed the editor's checks; here none does, as the lab's cables join
        # the two devices.
        commit = pw_page.get_by_role("button", name="Commit to reservation", exact=True)
        expect(commit).to_be_enabled(timeout=WAIT_MS)
