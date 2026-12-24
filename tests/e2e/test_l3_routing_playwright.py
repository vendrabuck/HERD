"""Playwright e2e coverage for the topology editor's Routing panel (ADR 0014
phase 2, issue #34).

Creates a real Layer 3 Switch device (its own uploaded mock_l3 driver and
template, so this test does not depend on anything the seed script happens to
provide), gives it a config version with one interface carrying a prefixed
IP, cables it to a seeded DUT device, and opens a topology whose canvas
carries both. The Routing panel is exercised through genuine UI interaction
(select the switch node, fill and submit the Add-route form, Save); the
backend effect is proven via API READ-BACK (the standing e2e rule; see
CLAUDE.md's E2E section) rather than trusting the UI's own acknowledgment:
`GET /cabling/topologies/{id}` must show the saved node's `data.l3`. The
second half edits that route to an unparseable destination, saves again, and
asserts the resulting validation problem renders as the red route-count
badge on the canvas node and the "Routing intent has N problems" toast (E5).

Only the DUT device is seed-dependent (`dut_only=true`, AVAILABLE, exclusive,
at least one port); if none exists this skips with a clear reason. Every
other entity (driver, template, switch device, config version, connection,
topology) is created and torn down by this test.
"""

import io
import re
import tarfile
import uuid
from pathlib import Path
from typing import Callable

import pytest
from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, pw_api, pw_login

MOCK_L3_DIR = Path(__file__).resolve().parents[2] / "drivers" / "mock_l3"


def _mock_l3_tarball() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name in ("driver.py", "driver_metadata.json"):
            tf.add(MOCK_L3_DIR / name, arcname=name)
    return buf.getvalue()


def _find_available_dut(page):
    """One seeded, AVAILABLE, exclusive DUT device with at least one port
    (mirrors conftest.py's pw_two_devices_with_ports filter, single-device
    since only one DUT is needed here)."""
    resp = pw_api(page, "GET", "/inventory/devices?limit=100&dut_only=true", allow_errors=True)
    if resp.status_code != 200:
        return None
    payload = resp.json()
    items = payload.get("items", payload) if isinstance(payload, dict) else payload
    for d in items:
        if d.get("status") != "AVAILABLE" or not d.get("exclusive", True):
            continue
        ports = pw_api(page, "GET", f"/inventory/devices/{d['id']}/ports").json()
        if len(ports) >= 1:
            return d, ports[0]
    return None


@pytest.fixture
def l3_switch_setup(pw_page):
    """Uploads a uniquely-named mock_l3 driver/template, creates one Layer 3
    Switch device with a config version (one interface, a prefixed IP), finds
    a seeded DUT, and cables the two together. Yields the assembled dict;
    tears every created entity back down afterward regardless of outcome.

    Review fix F13 (issue #34): each successful POST appends its own teardown
    call to `cleanup`, in creation order, instead of the four skip branches
    each hand-listing a different prefix of the same DELETE calls (a trap for
    drift: the connection-failure branch above once cleaned up device,
    template, and driver but not, say, a group-membership join). `_run_cleanup`
    replays that one list in REVERSE (last created, first deleted) on every
    skip path and on the normal post-yield teardown, so both run the exact
    same code. No entry is appended for the config version or the group-
    membership join: both are owned by the device row (device_group_devices
    declares `device_id` with `ondelete="CASCADE"` in both the model,
    services/inventory/app/models/device_group.py, and the migration that
    created it, services/inventory/migrations/versions/0009_device_groups.py;
    inventory_service.delete_device issues a real ORM `db.delete(device)` +
    commit, a genuine SQL DELETE the database's own FK cascade applies to),
    so deleting the switch device below already removes both.
    """
    page = pw_page
    pw_login(page)

    dut_found = _find_available_dut(page)
    if not dut_found:
        pytest.skip("no seeded AVAILABLE/exclusive DUT device with a port for the L3 e2e")
    dut, dut_port = dut_found

    suffix = uuid.uuid4().hex[:8]
    cleanup: list[Callable[[], None]] = []

    def run_cleanup() -> None:
        for teardown in reversed(cleanup):
            teardown()

    driver_resp = pw_api(
        page,
        "POST",
        "/inventory/drivers",
        files={"file": ("mock_l3.tar.gz", _mock_l3_tarball(), "application/gzip")},
        data={
            "name": f"e2e-mock-l3-{suffix}",
            "connection_type": "Layer 3 Switch",
            "description": "e2e routing panel test driver",
        },
        allow_errors=True,
    )
    if driver_resp.status_code not in (200, 201):
        run_cleanup()
        pytest.skip(
            f"could not upload the mock L3 driver: {driver_resp.status_code} {driver_resp.text}"
        )
    driver = driver_resp.json()
    cleanup.append(
        lambda: pw_api(page, "DELETE", f"/inventory/drivers/{driver['id']}", allow_errors=True)
    )

    template_resp = pw_api(
        page,
        "POST",
        "/inventory/templates",
        json={
            "name": f"e2e-mock-l3-tmpl-{suffix}",
            "template_type": "device",
            "driver_id": driver["id"],
            "vendor": "E2EVendor",
            "model": "MockL3Switch",
            "sections": [
                {
                    "name": "General",
                    "fields": [{"key": "model", "label": "Model", "type": "string"}],
                }
            ],
        },
        allow_errors=True,
    )
    if template_resp.status_code not in (200, 201):
        run_cleanup()
        pytest.skip(
            f"could not create the L3 template: {template_resp.status_code} {template_resp.text}"
        )
    template = template_resp.json()
    cleanup.append(
        lambda: pw_api(page, "DELETE", f"/inventory/templates/{template['id']}", allow_errors=True)
    )

    device_resp = pw_api(
        page,
        "POST",
        "/inventory/devices",
        json={
            "name": f"e2e-l3-switch-{suffix}",
            "template_id": template["id"],
            "topology_type": "PHYSICAL",
            "status": "AVAILABLE",
            "field_data": {"model": "test"},
        },
        allow_errors=True,
    )
    if device_resp.status_code not in (200, 201):
        run_cleanup()
        pytest.skip(
            f"could not create the L3 switch device: {device_resp.status_code} {device_resp.text}"
        )
    switch = device_resp.json()
    cleanup.append(
        lambda: pw_api(page, "DELETE", f"/inventory/devices/{switch['id']}", allow_errors=True)
    )

    config_resp = pw_api(
        page,
        "POST",
        f"/inventory/devices/{switch['id']}/config-versions",
        json={
            "config": {"interfaces": [{"name": "eth0", "ip": "10.20.0.1/24", "zone": "trust"}]},
            "description": "e2e routing panel test config",
        },
        allow_errors=True,
    )
    if config_resp.status_code not in (200, 201):
        run_cleanup()
        pytest.skip(
            f"could not create the switch config version: "
            f"{config_resp.status_code} {config_resp.text}"
        )

    # Every device auto-joins the "No Pool" default device group at create
    # time, but the seed script moves seeded devices into named groups
    # (removing them from "No Pool" as it goes). A freshly created switch
    # (still in "No Pool" only) and a seeded DUT (in some other, disjoint
    # group) therefore share no group, and cabling enforces device-group
    # boundaries (issue #392): join the switch into the DUT's first group so
    # the connection below is not refused as cross-group. No cleanup entry:
    # the membership row is removed automatically when the switch device is
    # deleted (see the fixture docstring).
    dut_groups_resp = pw_api(page, "GET", f"/inventory/device-groups/device/{dut['id']}")
    dut_groups = dut_groups_resp.json()
    if dut_groups:
        pw_api(
            page,
            "POST",
            f"/inventory/device-groups/{dut_groups[0]['id']}/devices/bulk",
            json={"device_ids": [switch["id"]]},
            allow_errors=True,
        )

    connection_resp = pw_api(
        page,
        "POST",
        "/cabling/connections",
        json={
            "device_a_id": dut["id"],
            "port_a": dut_port["name"],
            "device_b_id": switch["id"],
            "port_b": "eth0",
            "connection_type": "L1",
        },
        allow_errors=True,
    )
    if connection_resp.status_code not in (200, 201):
        run_cleanup()
        pytest.skip(
            f"could not cable the switch to the DUT: "
            f"{connection_resp.status_code} {connection_resp.text}"
        )
    connection = connection_resp.json()
    cleanup.append(
        lambda: pw_api(
            page, "DELETE", f"/cabling/connections/{connection['id']}", allow_errors=True
        )
    )

    yield {
        "dut": dut,
        "switch": switch,
        "driver": driver,
        "template": template,
        "connection": connection,
    }

    run_cleanup()


# A point at the left edge, horizontally clear of the bottom-centre toaster
# (react-hot-toast, `App.tsx`, issue #942): a toast is centred and far narrower
# than the viewport (a success toast at most 350 px, a custom toast such as the
# fork save toast about 450 px), so x = 5 is outside every toast at any e2e
# viewport.
_OFF_TOASTER = (5, 400)


def _click_save(page) -> None:
    """Click the topology editor's Save once every earlier toast is gone.

    Since issue #942 toasts sit at the bottom centre, so a toast no longer
    covers Save and the pointer resting on Save no longer pauses one. The wait
    stays for attribution: a second save that fails the same way raises the
    same "Routing intent has 1 problem" text, and with the earlier toast still
    up the caller's assertion would match the stale toast (or two elements).
    The pointer is parked off the toaster first because react-hot-toast pauses
    a toast's timer while the pointer is over it, wherever the last action
    left it.
    """
    page.mouse.move(*_OFF_TOASTER)
    expect(page.locator("[data-rht-toaster] [role='status']")).to_have_count(0, timeout=10_000)
    page.get_by_role("button", name="Save", exact=True).click()


def _canvas_with_switch_and_dut(dut_id: str, switch_id: str) -> dict:
    return {
        "nodes": [
            {
                "id": "n-dut",
                "type": "deviceNode",
                "position": {"x": 0, "y": 0},
                "data": {"device": {"id": dut_id}},
            },
            {
                "id": "n-switch",
                "type": "deviceNode",
                "position": {"x": 300, "y": 0},
                "data": {"device": {"id": switch_id}},
            },
        ],
        "edges": [
            {
                "id": "e1",
                "source": "n-dut",
                "target": "n-switch",
                "type": "layerEdge",
                "data": {"layer": "L1", "isProposal": False},
            }
        ],
    }


def test_add_route_saves_then_edit_to_bad_destination_shows_red_badge_and_toast(
    pw_page, l3_switch_setup
):
    page = pw_page
    setup = l3_switch_setup
    switch_id = setup["switch"]["id"]
    switch_name = setup["switch"]["name"]

    topo_resp = pw_api(
        page,
        "POST",
        "/cabling/topologies",
        json={"name": f"e2e-l3-routing-{uuid.uuid4().hex[:8]}"},
    )
    topology = topo_resp.json()
    # Review fix F13 (issue #34): the topology is deleted in `finally` rather
    # than only as the test's last statement, so a failed assertion anywhere
    # below still tears it down. Without this, a failure left the topology
    # referencing the switch device, and the fixture's own teardown (which
    # always runs, since it is a fixture) then deleted that device out from
    # under the leaked topology's canvas_data.
    try:
        put_resp = pw_api(
            page,
            "PUT",
            f"/cabling/topologies/{topology['id']}",
            json={"canvas_data": _canvas_with_switch_and_dut(setup["dut"]["id"], switch_id)},
        )
        assert put_resp.status_code == 200, put_resp.text

        page.goto(f"{HOST_BASE_URL}/topology/{topology['id']}")
        expect(page.locator(".react-flow")).to_be_visible(timeout=15_000)

        switch_node = page.locator(".react-flow__node").filter(has_text=switch_name)
        expect(switch_node).to_be_visible(timeout=15_000)
        switch_node.click()

        expect(page.get_by_text("Routing", exact=True)).to_be_visible(timeout=10_000)

        page.get_by_label("New destination", exact=True).fill("10.20.1.0/24")
        page.get_by_label("New interface", exact=True).fill("eth0")
        add_button = page.get_by_role("button", name="Add route", exact=True)
        expect(add_button).to_be_enabled()
        add_button.click()

        _click_save(page)
        expect(page.get_by_text("Topology saved")).to_be_visible(timeout=15_000)

        # Backend effect via API read-back (the standing e2e rule): the saved
        # canvas_data carries data.l3 on the switch node.
        saved = pw_api(page, "GET", f"/cabling/topologies/{topology['id']}").json()
        switch_node_data = next(
            n["data"] for n in saved["canvas_data"]["nodes"] if n["id"] == "n-switch"
        )
        expected_route = {
            "destination": "10.20.1.0/24",
            "next_hop": None,
            "interface": "eth0",
            "virtual_router": None,
        }
        assert switch_node_data.get("l3") == {"routes": [expected_route]}, switch_node_data

        # Edit the route to a bad destination and save again.
        # exact=True: "Destination" (the existing row) is otherwise a
        # substring match against "New destination" (the Add-route staging
        # form) too.
        page.get_by_label("Destination", exact=True).fill("not-an-ip")
        _click_save(page)

        expect(page.get_by_text("Routing intent has 1 problem", exact=False)).to_be_visible(
            timeout=15_000
        )
        # exact=True: the toast text above also contains "l3_bad_destination"
        # as a substring, so this disambiguates to the Routing panel's own
        # reason line.
        expect(page.get_by_text("l3_bad_destination", exact=True)).to_be_visible(timeout=10_000)

        badge = page.get_by_text("1 route", exact=True)
        expect(badge).to_be_visible()
        badge_class = badge.get_attribute("class") or ""
        assert "bg-red-600" in badge_class, badge_class

        # ADR 0014 addendum X-I (issue #755): a virtual router the switch's
        # config does not declare is refused, and the panel outlines the
        # Virtual router box rather than leaving the reason string to be
        # mapped onto a column by eye. Repaired destination first, so the only
        # remaining problem is the VRF one.
        page.get_by_label("Destination", exact=True).fill("10.20.1.0/24")
        page.get_by_label("Virtual router", exact=True).fill("no-such-vrf")
        _click_save(page)

        expect(page.get_by_text("Routing intent has 1 problem", exact=False)).to_be_visible(
            timeout=15_000
        )
        expect(page.get_by_text("l3_unknown_virtual_router", exact=True)).to_be_visible(
            timeout=10_000
        )
        vrf_input = page.get_by_label("Virtual router", exact=True)
        vrf_class = vrf_input.get_attribute("class") or ""
        assert "border-red-400" in vrf_class, vrf_class
        iface_class = page.get_by_label("Interface", exact=True).get_attribute("class") or ""
        assert "border-red-400" not in iface_class, iface_class
    finally:
        pw_api(page, "DELETE", f"/cabling/topologies/{topology['id']}", allow_errors=True)


def test_a_switch_over_the_route_limit_shows_the_refusal_after_save(pw_page, l3_switch_setup):
    """Issue #1493: a switch carrying 1,001 distinct routes is refused by validation
    as l3_malformed, and the editor shows it: the save's routing toast names the
    reason, and the validate response the editor itself requested (captured from the
    browser, not re-asked through the API) carries the message naming the switch and
    the limit. The routes are written through the API (entering 1,001 through the form
    is not the point). The Routing panel is deliberately NOT opened on this switch: it
    would mount 1,001 editable rows, a slow render on a slow runner that this test does
    not need; the panel's rendering of a switch-level detail is pinned by
    `RoutingPanel.test.tsx` (`appends the detail message for l3_malformed-style
    switch-level reasons`)."""
    page = pw_page
    setup = l3_switch_setup
    switch_id = setup["switch"]["id"]
    switch_name = setup["switch"]["name"]

    canvas = _canvas_with_switch_and_dut(setup["dut"]["id"], switch_id)
    routes = [
        {
            "destination": f"10.{100 + i // 256}.{i % 256}.0/24",
            "next_hop": None,
            "interface": "eth0",
            "virtual_router": None,
        }
        for i in range(1001)
    ]
    for node in canvas["nodes"]:
        if node["id"] == "n-switch":
            node["data"]["l3"] = {"routes": routes}

    topology = pw_api(
        page,
        "POST",
        "/cabling/topologies",
        json={"name": f"e2e-l3-route-limit-{uuid.uuid4().hex[:8]}"},
    ).json()
    try:
        put_resp = pw_api(
            page, "PUT", f"/cabling/topologies/{topology['id']}", json={"canvas_data": canvas}
        )
        assert put_resp.status_code == 200, put_resp.text

        page.goto(f"{HOST_BASE_URL}/topology/{topology['id']}")
        expect(page.locator(".react-flow")).to_be_visible(timeout=15_000)
        switch_node = page.locator(".react-flow__node").filter(has_text=switch_name)
        expect(switch_node).to_be_visible(timeout=15_000)

        # The editor validates after the save (only a canvas with routing intent);
        # wait for that very response rather than asking the API again.
        with page.expect_response(
            lambda r: (
                r.request.method == "POST"
                and r.url.endswith(f"/api/cabling/topologies/{topology['id']}/validate")
            ),
            timeout=30_000,
        ) as validated:
            _click_save(page)
        assert validated.value.status == 200, validated.value.status
        assert [(r["reason"], r["detail"]) for r in validated.value.json()["invalid_routes"]] == [
            (
                "l3_malformed",
                f"switch {switch_id} has 1001 distinct routes; a switch carries at most 1000",
            )
        ]

        toast = page.locator("[data-rht-toaster] [role='status']").filter(
            has_text="Routing intent has 1 problem"
        )
        expect(toast).to_be_visible(timeout=15_000)
        expect(toast).to_contain_text("l3_malformed")
    finally:
        pw_api(page, "DELETE", f"/cabling/topologies/{topology['id']}", allow_errors=True)


_RESERVE_QUESTION = "Save before you reserve?"


def test_reserve_on_an_untouched_canvas_with_an_untyped_switch_does_not_ask(
    pw_page, l3_switch_setup
):
    """Issue #1653: a switch stored with routes and no `type` (an import, a raw
    PUT, a save older than the seed fix) is typed `deviceNode` by the load, and
    the question Reserve asks about an unsaved canvas (TOPO-UI-9) must read its
    routes the same way before and after that. Untouched, Reserve opens the form
    with no question; after a route is added in the Routing panel, it asks. No
    reservation is created: each dialog is cancelled."""
    page = pw_page
    setup = l3_switch_setup
    switch_name = setup["switch"]["name"]

    canvas = _canvas_with_switch_and_dut(setup["dut"]["id"], setup["switch"]["id"])
    # No line: Reserve is disabled while a line is invalid, and this test is
    # about the routes only.
    canvas["edges"] = []
    for node in canvas["nodes"]:
        if node["id"] == "n-switch":
            del node["type"]
            node["data"]["l3"] = {
                "routes": [
                    {
                        "destination": "10.20.1.0/24",
                        "next_hop": None,
                        "interface": "eth0",
                        "virtual_router": None,
                    }
                ]
            }

    topology = pw_api(
        page,
        "POST",
        "/cabling/topologies",
        json={"name": f"e2e-l3-untyped-{uuid.uuid4().hex[:8]}"},
    ).json()
    try:
        put_resp = pw_api(
            page, "PUT", f"/cabling/topologies/{topology['id']}", json={"canvas_data": canvas}
        )
        assert put_resp.status_code == 200, put_resp.text
        stored = pw_api(page, "GET", f"/cabling/topologies/{topology['id']}").json()
        stored_switch = next(n for n in stored["canvas_data"]["nodes"] if n["id"] == "n-switch")
        assert "type" not in stored_switch, stored_switch

        page.goto(f"{HOST_BASE_URL}/topology/{topology['id']}")
        expect(page.locator(".react-flow")).to_be_visible(timeout=15_000)
        switch_node = page.get_by_role("group", name=f"Device {switch_name}", exact=True)
        expect(switch_node).to_be_visible(timeout=15_000)

        reserve = page.get_by_role("button", name=re.compile(r"^Reserve Topology "))
        expect(reserve).to_be_enabled(timeout=15_000)
        reserve.click()
        dialog = page.locator("dialog[open]")
        expect(dialog.get_by_label("Purpose (optional)")).to_be_visible(timeout=15_000)
        dialog.get_by_role("button", name="Cancel", exact=True).click()
        expect(page.locator("dialog[open]")).to_have_count(0, timeout=10_000)

        # The control: a real routing edit asks.
        switch_node.click()
        page.get_by_label("New destination", exact=True).fill("10.20.2.0/24")
        page.get_by_label("New interface", exact=True).fill("eth0")
        page.get_by_role("button", name="Add route", exact=True).click()
        reserve.click()
        question = page.get_by_role("dialog", name=_RESERVE_QUESTION, exact=True)
        expect(question).to_be_visible(timeout=10_000)
        question.get_by_role("button", name="Keep editing", exact=True).click()
        expect(page.locator("dialog[open]")).to_have_count(0, timeout=10_000)
    finally:
        pw_api(page, "DELETE", f"/cabling/topologies/{topology['id']}", allow_errors=True)
