"""Playwright e2e tests for the port picker of the two wiring dialogs.

The editor's wiring dialog and the admin's multi-connection dialog share one port
picker (docs/specs/topology.md, TOPO-WIRE-9 to TOPO-WIRE-12). These tests hold what
only a real browser shows: a layout (a long name beside the Remove button), rows that
react-window mounts a render after a filter is cleared, the live region with the focus
left where it is, and a line from a device back to itself drawn on the canvas.

Each test gets two devices of its own with forty ports each, so every port is free and
a column holds more rows than it shows, whatever the stack has been through. One port
name is 255 characters without a space, the longest inventory takes.
"""

import re
import uuid

import pytest
from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, driver_tarball, log_cleanup_failure, pw_api, pw_login
from .editor_checks import pointer_drag, wait_canvas_ready

PORTS = 40
LONG_NAME = "x" * 255
SELF_REFUSAL = "Cannot connect a port to itself"
# Marks an element, and is true the first time the element is seen.
MARK_AND_TELL = "el => !el.dataset.seen && !!(el.dataset.seen = 'yes')"


@pytest.fixture
def lab(pw_page):
    """Two devices with ``PORTS`` ports each, the first one also with a port named
    ``LONG_NAME``, and a topology that holds both. ``create`` makes one thing more for a
    test. Everything is removed afterwards, in reverse order: what the test made, the
    topology, the devices, the templates, the driver."""
    pw_login(pw_page)
    suffix = uuid.uuid4().hex[:10]
    created: list[tuple[str, str]] = []

    def create(kind: str, path: str, remove: str, **body) -> dict:
        row = pw_api(pw_page, "POST", path, **body).json()
        created.append((kind, f"{remove}/{row['id']}"))
        return row

    try:
        driver = create(
            "driver",
            "/inventory/drivers",
            "/inventory/drivers",
            files={"file": ("e2e-picker-driver.tar.gz", driver_tarball(), "application/gzip")},
            data={"name": f"e2e-picker-drv-{suffix}", "connection_type": "Management"},
        )
        sections = [{"name": "General", "fields": []}]
        device_template = create(
            "device template",
            "/inventory/templates",
            "/inventory/templates",
            json={
                "name": f"e2e-picker-devtmpl-{suffix}",
                "template_type": "device",
                "driver_id": driver["id"],
                "vendor": "e2e-picker",
                "model": "fixture",
                "sections": sections,
            },
        )
        port_template = create(
            "port template",
            "/inventory/templates",
            "/inventory/templates",
            json={
                "name": f"e2e-picker-porttmpl-{suffix}",
                "template_type": "port",
                "sections": sections,
            },
        )
        devices = []
        for label in ("a", "b"):
            device = create(
                "device",
                "/inventory/devices",
                "/inventory/devices",
                json={
                    "name": f"e2e-picker-{label}-{suffix}",
                    "template_id": device_template["id"],
                    "topology_type": "PHYSICAL",
                },
            )
            pw_api(
                pw_page,
                "POST",
                f"/inventory/devices/{device['id']}/ports/bulk",
                json={
                    "name_prefix": f"{label}-",
                    "starting_index": 1,
                    "instances": PORTS,
                    "template_id": port_template["id"],
                },
            )
            devices.append(device)
        pw_api(
            pw_page,
            "POST",
            f"/inventory/devices/{devices[0]['id']}/ports",
            json={"name": LONG_NAME, "template_id": port_template["id"], "field_data": {}},
        )
        topology = create(
            "topology",
            "/cabling/topologies",
            "/cabling/topologies",
            json={"name": f"e2e-picker-{suffix}"},
        )
        nodes = [
            {
                "id": f"n-{label}",
                "type": "deviceNode",
                "position": {"x": x, "y": 150},
                "data": {"device": {"id": device["id"]}},
            }
            for label, x, device in zip("ab", (100, 500), devices)
        ]
        pw_api(
            pw_page,
            "PUT",
            f"/cabling/topologies/{topology['id']}",
            json={"canvas_data": {"nodes": nodes, "edges": []}},
        )
        yield {"a": devices[0], "b": devices[1], "topology": topology, "create": create}
    finally:
        for kind, path in reversed(created):
            resp = pw_api(pw_page, "DELETE", path, allow_errors=True)
            log_cleanup_failure(kind, path, resp)


def _handle(page, node: str, side: str):
    return page.locator(f'[data-id="{node}"] .react-flow__handle-{side}')


def _open_wiring(page, lab, source=("n-a", "right"), target=("n-b", "left")):
    page.goto(f"{HOST_BASE_URL}/topology/{lab['topology']['id']}")
    wait_canvas_ready(page)
    pointer_drag(page, _handle(page, *source), _handle(page, *target))
    return _ready(page)


def _open_multi(page, lab):
    page.goto(f"{HOST_BASE_URL}/admin/connections")
    page.get_by_role("button", name="Create Connection").click()
    for device in (lab["a"], lab["b"]):
        page.get_by_placeholder("Search devices...").first.fill(device["name"])
        page.get_by_role("button", name=device["name"], exact=True).click()
    return _ready(page)


def _ready(page):
    """The open dialog, once both columns hold ports that can be picked."""
    dialog = page.locator("dialog[open]")
    for side in ("source", "target"):
        free = _column(dialog, side).locator('[data-port-id][aria-disabled="false"]')
        expect(free.first).to_be_visible()
    return dialog


def _column(dialog, side: str):
    return dialog.get_by_test_id(f"port-column-{side}")


def _row(dialog, side: str, name: str):
    """The row of the port of exactly this name; the row's text also holds its tag."""
    return (
        _column(dialog, side)
        .locator("[data-port-id]")
        .filter(has=dialog.page.get_by_text(name, exact=True))
    )


def _on_screen(dialog, side: str) -> list[str]:
    """The names of the first rows of a column, in the order it shows them. Ports made in
    one request come back in no fixed order, and only rows on screen are in the page."""
    rows = _column(dialog, side).locator("[data-port-id] .font-mono")
    return [name.strip() for name in rows.all_inner_texts()][:6]


def _filter(dialog, side: str, text: str) -> None:
    dialog.get_by_label(f"Filter {side} ports").fill(text)


def _connect(dialog, source: str, target: str) -> None:
    _row(dialog, "source", source).click()
    _row(dialog, "target", target).click()


@pytest.mark.parametrize("open_dialog", [_open_wiring, _open_multi], ids=["wiring", "multi"])
def test_a_cleared_filter_puts_the_line_back_on_its_port(pw_page, lab, open_dialog):
    dialog = open_dialog(pw_page, lab)
    names = _on_screen(dialog, "target")
    wired = names[1]
    _connect(dialog, _on_screen(dialog, "source")[0], wired)
    line = dialog.locator("svg path[data-testid*='-line-']")
    expect(line).to_have_attribute("opacity", "1")
    drawn = line.get_attribute("d")

    _filter(dialog, "target", next(name for name in names if name not in wired))
    expect(line).to_have_attribute("opacity", "0.35")
    assert line.get_attribute("d") != drawn
    # Nothing scrolls, resizes, or draws between the clearing and the check.
    _filter(dialog, "target", "")
    expect(line).to_have_attribute("opacity", "1")
    expect(line).to_have_attribute("d", drawn)


@pytest.mark.parametrize("open_dialog", [_open_wiring, _open_multi], ids=["wiring", "multi"])
def test_a_long_port_name_leaves_the_remove_button_in_view(pw_page, lab, open_dialog):
    dialog = open_dialog(pw_page, lab)
    _filter(dialog, "source", LONG_NAME)
    short = _on_screen(dialog, "target")[0]
    _connect(dialog, LONG_NAME, short)
    dialog.get_by_role("button", name="Review (1)").click()
    strip = dialog.get_by_test_id("review-strip")
    remove = strip.get_by_role("button", name=f"Remove {LONG_NAME} to {short}", exact=True)
    box, button = strip.bounding_box(), remove.bounding_box()
    other = strip.get_by_text(short, exact=True).bounding_box()
    assert box and button and other
    for inner in (button, other):
        assert inner["width"] > 0
        assert inner["x"] >= box["x"]
        assert inner["x"] + inner["width"] <= box["x"] + box["width"]
    # The short name keeps its shape: one line of text, wider than it is high.
    assert other["width"] > other["height"]
    # No sideways scroll either.
    assert strip.evaluate("el => el.scrollWidth <= el.clientWidth")
    remove.click()
    expect(dialog.get_by_role("button", name="Review (0)")).to_be_visible()


def test_a_refusal_from_the_keyboard_is_announced_and_keeps_the_focus(pw_page, lab):
    dialog = _open_wiring(pw_page, lab)
    # Every port of the right device is in use after this, so nothing is left to pair.
    one_to_one = dialog.get_by_role("button", name="Connect 1:1 in order")
    one_to_one.click()
    expect(dialog.get_by_role("button", name=f"Review ({PORTS})")).to_be_visible()
    expect(dialog.get_by_role("alert")).to_have_count(0)

    one_to_one.focus()
    for _ in range(2):
        pw_page.keyboard.press("Enter")
        alert = dialog.get_by_role("alert")
        expect(alert).to_have_text("No free ports left to pair")
        expect(one_to_one).to_be_focused()
        # The same words again are a new element, which is what is read out again.
        assert alert.evaluate(MARK_AND_TELL)


def test_one_device_on_both_sides_never_joins_a_port_to_itself(pw_page, lab):
    dialog = _open_wiring(pw_page, lab, target=("n-a", "top"))
    expect(dialog).to_have_accessible_name(f"Wire {lab['a']['name']} to {lab['a']['name']}")

    one, two = _on_screen(dialog, "source")[:2]
    _connect(dialog, one, one)
    expect(dialog.get_by_role("alert")).to_have_text(SELF_REFUSAL)
    expect(dialog.get_by_role("button", name="Add connections")).to_be_disabled()
    pointer_drag(pw_page, _row(dialog, "target", two), _row(dialog, "source", two))
    expect(dialog.get_by_role("alert")).to_have_text(SELF_REFUSAL)
    expect(dialog.get_by_role("button", name="Review (0)")).to_be_visible()

    _connect(dialog, one, two)
    for side in ("source", "target"):
        for name in (one, two):
            expect(_row(dialog, side, name)).to_have_attribute("aria-disabled", "true")

    # The rest pair as neighbours: 41 ports less the 2 in use leaves 39, so 19 lines.
    dialog.get_by_role("button", name="Connect 1:1 in order").click()
    dialog.get_by_role("button", name=re.compile(r"^Add 20 connections$")).click()
    expect(pw_page.locator("dialog[open]")).to_have_count(0)

    path = f"/cabling/topologies/{lab['topology']['id']}"
    with pw_page.expect_response(
        lambda r: r.request.method == "PUT" and r.url.endswith(path)
    ) as saved:
        pw_page.get_by_role("button", name="Save", exact=True).click()
    assert saved.value.ok
    edges = pw_api(pw_page, "GET", path).json()["canvas_data"]["edges"]
    ends = [(e["data"]["source_port_name"], e["data"]["target_port_name"]) for e in edges]
    assert len(ends) == 20
    names = [name for pair in ends for name in pair]
    assert len(set(names)) == len(names), "a port carries two lines, or a line joins it to itself"


def test_the_quick_connect_offers_a_port_on_one_side_only(pw_page, lab):
    page = pw_page
    page.goto(f"{HOST_BASE_URL}/topology/{lab['topology']['id']}")
    wait_canvas_ready(page)
    page.get_by_role("button", name="Quick connect").click()
    pointer_drag(page, _handle(page, "n-a", "right"), _handle(page, "n-a", "top"))
    dialog = page.locator("dialog[open]")
    source, target = dialog.get_by_label("Source port"), dialog.get_by_label("Target port")
    value = source.locator("option", has_text=re.compile(r"a-1\W")).get_attribute("value")
    source.select_option(value)
    option = target.locator(f'option[value="{value}"]')
    expect(option).to_be_disabled()
    expect(option).to_contain_text("(already picked)")
    other = target.locator("option", has_text=re.compile(r"a-2\W")).get_attribute("value")
    target.select_option(other)
    dialog.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("dialog[open]")).to_have_count(0)


def test_a_line_from_a_csv_import_uses_its_ports(pw_page, lab):
    page, a, b, topology = pw_page, lab["a"]["name"], lab["b"]["name"], lab["topology"]
    # The import takes only a line whose two ports a cable joins.
    ports = {
        "device_a_id": lab["a"]["id"],
        "port_a": "a-1",
        "device_b_id": lab["b"]["id"],
        "port_b": "b-1",
    }
    lab["create"]("cable", "/cabling/connections", "/cabling/connections", json=ports)
    text = (
        "topology_name,source_device,source_port,target_device,target_port,layer,topology_id\n"
        f"{topology['name']},{a},a-1,{b},b-1,L1,{topology['id']}\n"
    )
    report = pw_api(
        page,
        "POST",
        "/cabling/topologies/import?format=csv&dry_run=false",
        files={"file": ("line.csv", text, "text/csv")},
    )
    assert report.json()["updated"] == 1, report.text
    path = f"/cabling/topologies/{topology['id']}"
    imported = pw_api(page, "GET", path).json()
    canvas = imported["canvas_data"]
    assert "source_port_id" not in canvas["edges"][0]["data"]
    # An import puts every device at one place; the line stays as it was imported.
    for node in canvas["nodes"]:
        node["position"] = {"x": 100 if node["id"] == f"node-{a}" else 500, "y": 150}
    body = {"canvas_data": canvas, "expected_revision": imported["revision"]}
    pw_api(page, "PUT", path, json=body)

    ends = {"source": (f"node-{a}", "right"), "target": (f"node-{b}", "left")}
    dialog = _open_wiring(page, lab, **ends)
    for side, used, free in (("source", "a-1", "a-10"), ("target", "b-1", "b-10")):
        _filter(dialog, side, used)
        expect(_row(dialog, side, free)).to_have_attribute("aria-disabled", "false")
        expect(_row(dialog, side, used)).to_have_attribute("aria-disabled", "true")
        _row(dialog, side, used).click(force=True)
        expect(dialog.get_by_role("alert")).to_have_text(
            f"{used} is already connected on the canvas"
        )
    dialog.get_by_role("button", name="Cancel").click()

    page.get_by_role("button", name="Quick connect").click()
    pointer_drag(page, _handle(page, *ends["source"]), _handle(page, *ends["target"]))
    for side, used in (("Source", "a-1"), ("Target", "b-1")):
        options = page.locator("dialog[open]").get_by_label(f"{side} port").locator("option")
        in_use = options.filter(has_text="(already connected)")
        expect(in_use).to_have_count(1)
        expect(in_use).to_contain_text(used)
        expect(in_use).to_be_disabled()
