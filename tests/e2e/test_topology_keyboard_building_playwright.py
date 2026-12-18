"""Playwright e2e: build and save a topology with the keyboard alone (issue #1323).

Every step a pointer takes to build a topology has a keyboard path: the
equipment browser's "Add to canvas" button (named "Add to canvas: <device>")
places a device at the canvas centre, a node is selected with Enter and added
to the selection with the multi-selection key plus Enter (React Flow's key,
which the editor passes explicitly: Meta when the browser's user agent contains
"Mac", Control otherwise; the test reads the user agent and holds the same
key), the toolbar's "Connect selected" opens the wiring dialog for the two
selected devices, a free port row on each side is armed and paired with Enter,
and Save is a button. No step here moves or clicks the mouse: focus moves only
by Tab and Shift+Tab presses, and each target is found by reading the focused
element.

The effect is asserted through the API read-back, not the DOM: the saved
canvas holds both devices at different positions (repeated adds at one centre
must not stack) and exactly one line between them carrying the two chosen
port names, and none of React Flow's view state on a node or the line, though
both nodes were selected at Save (issue #1655); reopened, nothing is selected.
The whole journey runs under a `JourneyWatch` (`tests/e2e/editor_checks.py`),
so a console error or a failed same-origin request at any step fails it.

It is part of the per-PR smoke pass (marker `smoke`, issue #1303), so it must
never skip: the `device_pair` fixture creates, through the API, a no-op
Management driver, two templates, and two PHYSICAL devices with three ports
each (`tests/e2e/editor_lab.py`), on every stack, seeded or not. The
topology is created in the test; it, then the devices, then the templates
and the driver are removed by the teardown contract's checked helpers.
"""

import time

import pytest
from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, pw_api, pw_login, pw_token
from .editor_checks import JourneyWatch, wait_canvas_ready
from .editor_lab import Cleanup, Lab, StackApi

pytestmark = [pytest.mark.smoke, pytest.mark.timeout(120)]

WAIT_MS = 15_000
# Slack for comparing node corners where the product compares node centres.
_AXIS_MARGIN_PX = 80

# Matches the focused element against one of: an id, an attribute value, or
# a button's exact text.
_FOCUS_MATCHES_JS = """([kind, name, value]) => {
    const el = document.activeElement;
    if (!el) return false;
    if (kind === "id") return el.id === value;
    if (kind === "attr") return el.getAttribute(name) === value;
    if (kind === "button") return el.tagName === "BUTTON" && el.textContent.trim() === value;
    return false;
}"""


def _press_until(page, key: str, match: tuple[str, str, str], limit: int = 200) -> None:
    """Press `key` until the focused element matches, failing after `limit` presses.

    Presses nothing when the element already has focus.
    """
    for _ in range(limit):
        if page.evaluate(_FOCUS_MATCHES_JS, list(match)):
            return
        page.keyboard.press(key)
    if not page.evaluate(_FOCUS_MATCHES_JS, list(match)):
        raise AssertionError(f"{key} x{limit} never focused {match}")


@pytest.fixture
def device_pair(pw_page):
    """Sign in, then two fresh palette devices of one topology type with three
    ports each, torn down after the test (cables none: every port is free)."""
    pw_login(pw_page)
    lab = Lab(StackApi(pw_token(pw_page)), "kbd")
    # Leave the topologies page the sign-in landed on before the test attaches
    # its JourneyWatch, so that page's loads are not aborted inside the journey.
    pw_page.goto("about:blank")
    try:
        yield lab.build(cables=0)
    finally:
        lab.teardown()


def _add_from_palette(page, name: str, key: str) -> None:
    """Type the device's name into the palette search and press its add button.

    `key` is the platform's command key, which with A selects the field's text.
    """
    _press_until(page, "Shift+Tab", ("id", "", "eq-search"))
    page.keyboard.press(f"{key}+A")
    page.keyboard.type(name)
    label = f"Add to canvas: {name}"
    expect(page.get_by_role("button", name=label, exact=True)).to_be_visible(timeout=WAIT_MS)
    _press_until(page, "Tab", ("attr", "aria-label", label))
    page.keyboard.press("Enter")
    expect(page.get_by_role("group", name=f"Device {name}", exact=True)).to_be_visible(
        timeout=WAIT_MS
    )


def _first_free_port(dialog, side: str, ports: list) -> dict:
    """The first port row on `side` that joins the tab order, as its port record.

    A row is tabindex 0 only when its port is free and the cabling query has
    answered (TOPO-WIRE-4). The devices are fresh and uncabled, so every port
    is free; reading the row from the dialog still waits for that query and
    pins which port the journey wires.
    """
    row = dialog.locator(f'[data-side="{side}"][tabindex="0"]').first
    expect(row).to_be_visible(timeout=WAIT_MS)
    port_id = row.get_attribute("data-port-id")
    by_id = {p["id"]: p for p in ports}
    assert port_id in by_id, (port_id, list(by_id))
    return by_id[port_id]


def test_keyboard_only_add_two_devices_connect_and_save(pw_page, device_pair):
    # React Flow's own rule for its multi-selection key (TOPO-UI-17).
    key = "Meta" if "Mac" in pw_page.evaluate("navigator.userAgent") else "Control"
    device_a, ports_a = device_pair.a.record, device_pair.a.ports
    device_b, ports_b = device_pair.b.record, device_pair.b.ports
    a_name, b_name = device_a["name"], device_b["name"]

    cleanup = Cleanup(device_pair.api)
    try:
        name = f"e2e-pw-keyboard-{int(time.time() * 1000)}"
        topology_id = cleanup.topology(name)
        with JourneyWatch(pw_page, HOST_BASE_URL):
            pw_page.goto(f"{HOST_BASE_URL}/topology/{topology_id}")
            wait_canvas_ready(pw_page)

            # Reach the palette search from the top of the page with Tab only.
            _press_until(pw_page, "Tab", ("id", "", "eq-search"))

            # --- Add both devices through their "Add to canvas" buttons.
            _add_from_palette(pw_page, a_name, key)
            _add_from_palette(pw_page, b_name, key)

            # --- Select A with Enter, then add B with the multi-selection key
            # plus Enter.
            _press_until(pw_page, "Tab", ("attr", "aria-label", f"Device {a_name}"))
            # A node reached by Tab shows a focus outline (WCAG 2.4.7).
            assert (
                pw_page.evaluate("getComputedStyle(document.activeElement).outlineStyle") == "solid"
            )
            pw_page.keyboard.press("Enter")
            note = pw_page.locator("#connect-selected-note")
            expect(note).to_have_text(
                "Ctrl-click (Cmd-click on a Mac) a second device to connect them", timeout=WAIT_MS
            )
            _press_until(pw_page, "Tab", ("attr", "aria-label", f"Device {b_name}"))
            pw_page.keyboard.down(key)
            # A beat for React Flow to see the held key: its key listener sets
            # React state, and only an effect on the next render copies it to
            # the store's multiSelectionActive, which the node's Enter reads
            # (@xyflow/react 13: useKeyPress, useGlobalKeyHandler). Nothing in
            # the DOM shows that effect has run, so there is no state to wait
            # for instead.
            pw_page.wait_for_timeout(100)
            pw_page.keyboard.press("Enter")
            pw_page.keyboard.up(key)
            expect(note).to_have_text(f"Connects {a_name} to {b_name}", timeout=WAIT_MS)

            # --- Connect selected opens the wiring dialog for the pair.
            _press_until(pw_page, "Shift+Tab", ("button", "", "Connect selected"))
            pw_page.keyboard.press("Enter")
            dialog = pw_page.locator("dialog[open]")
            expect(dialog).to_have_accessible_name(f"Wire {a_name} to {b_name}", timeout=WAIT_MS)

            # --- Arm a free source port and pair it with a free target port by
            # Enter.
            port_a = _first_free_port(dialog, "source", ports_a)
            port_b = _first_free_port(dialog, "target", ports_b)
            _press_until(pw_page, "Tab", ("attr", "data-testid", f"port-row-{port_a['id']}"))
            pw_page.keyboard.press("Enter")
            _press_until(pw_page, "Tab", ("attr", "data-testid", f"port-row-{port_b['id']}"))
            pw_page.keyboard.press("Enter")
            _press_until(pw_page, "Tab", ("button", "", "Add 1 connection"))
            pw_page.keyboard.press("Enter")
            expect(pw_page.locator("dialog[open]")).to_have_count(0, timeout=WAIT_MS)

            # --- Save from the keyboard. A dialog opened by Connect selected
            # hands focus back to that button when it closes (TOPO-UI-16), and
            # Save follows it in the toolbar: at most Use AI (focusable even when
            # AI is off, AI-UI-1), Reserve Topology, and the version description
            # lie between, so four Tab presses reach it (fewer when Reserve is
            # disabled).
            expect(
                pw_page.get_by_role("button", name="Connect selected", exact=True)
            ).to_be_focused(timeout=WAIT_MS)
            _press_until(pw_page, "Tab", ("button", "", "Save"), limit=4)
            pw_page.keyboard.press("Enter")
            expect(pw_page.get_by_text("Topology saved", exact=True)).to_be_visible(timeout=WAIT_MS)

        # --- Effect: the stored canvas.
        saved = pw_api(pw_page, "GET", f"/cabling/topologies/{topology_id}").json()
        nodes = saved["canvas_data"]["nodes"]
        by_device = {n["data"]["device"]["id"]: n for n in nodes if n.get("type") == "deviceNode"}
        assert set(by_device) == {device_a["id"], device_b["id"]}, nodes
        node_a, node_b = by_device[device_a["id"]], by_device[device_b["id"]]
        assert node_a["position"] != node_b["position"], "two adds at one centre stacked"

        edges = saved["canvas_data"]["edges"]
        assert len(edges) == 1, edges
        edge = edges[0]
        assert {edge["source"], edge["target"]} == {node_a["id"], node_b["id"]}
        assert edge["source"] == node_a["id"]
        # B's add found A on the centre slot and took a free slot beside it. Which
        # slot depends on the nodes' measured sizes, so the expected handles come
        # from the two saved positions: the line joins the nodes' facing sides
        # along the axis on which they lie further apart (TOPO-UI-16).
        handles = (edge["sourceHandle"], edge["targetHandle"])
        facing_pairs = {("top", "bottom"), ("bottom", "top"), ("left", "right"), ("right", "left")}
        assert handles in facing_pairs, edge
        dx = node_b["position"]["x"] - node_a["position"]["x"]
        dy = node_b["position"]["y"] - node_a["position"]["y"]
        # The handles compare node centres and these are top-left corners; the
        # two differ by half the difference of the node sizes, so the axis is
        # only asserted when one distance leads the other by a clear margin.
        if abs(abs(dx) - abs(dy)) > _AXIS_MARGIN_PX:
            if abs(dx) > abs(dy):
                expected = ("right", "left") if dx > 0 else ("left", "right")
            else:
                expected = ("bottom", "top") if dy > 0 else ("top", "bottom")
            assert handles == expected, (handles, node_a["position"], node_b["position"])
        assert edge["data"]["source_port_name"] == port_a["name"]
        assert edge["data"]["target_port_name"] == port_b["name"]

        # Issue #1655: both devices were selected when Save was pressed, and
        # React Flow had measured both; the stored canvas holds none of its view
        # state on a node or the line.
        for node in nodes:
            leaked = sorted(
                {"selected", "dragging", "resizing", "measured", "width", "height"} & set(node)
            )
            assert not leaked, (node["id"], leaked)
        leaked_edge = sorted({"selected", "animated", "style", "zIndex"} & set(edge))
        assert not leaked_edge, leaked_edge

        # Reopened, the canvas has nothing selected.
        pw_page.goto(f"{HOST_BASE_URL}/topology/{topology_id}")
        wait_canvas_ready(pw_page)
        expect(pw_page.locator(".react-flow__node")).to_have_count(2, timeout=WAIT_MS)
        expect(pw_page.locator(".react-flow__node.selected")).to_have_count(0)
        expect(pw_page.locator("#connect-selected-note")).to_have_text(
            "Click a device, then Ctrl-click (Cmd-click on a Mac) a second device to connect them",
            timeout=WAIT_MS,
        )
    finally:
        cleanup.close()
