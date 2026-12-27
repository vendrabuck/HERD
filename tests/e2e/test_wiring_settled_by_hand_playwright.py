"""Playwright e2e: the Wiring tab of an ended reservation names the admin's step for a row
whose switch was deleted, and shows the row as settled by hand after it (issue #2177,
WIRE-STATUS-4, WIRE-STATUS-14).

Self-seeds, as the admin, a mock L1 switch and two DUTs cabled to it. The switch refuses
`disconnect_ports` when the reservation is cancelled, so the cross-connect's row owes its
removal; the switch is then uncabled and deleted, and the next retry tick (every 60
seconds) records that it was not found. The tab has no control for the settle, so the test
calls the route as the page's own admin.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, pw_api, pw_login
from .test_wiring_switch_name_playwright import (
    _device,
    _dut_driver_tarball,
    _mock_l1_tarball,
    _poll,
)

HINT = "An admin can settle it after checking the switch by hand"
REASON = "e2e: the mock switch is gone"


def _seed(admin, created: dict, name: str, kind: str, package: bytes) -> str:
    """A driver and a template on it; the template's id."""
    files = {"file": (f"{name}.tar.gz", package, "application/gzip")}
    data = {"name": f"pw-settle-{name}", "connection_type": kind, "description": "e2e"}
    driver = pw_api(admin, "POST", "/inventory/drivers", files=files, data=data).json()["id"]
    created["drivers"].append(driver)
    keys = ("model", "mock_fail_actions")
    fields = [{"key": key, "label": key, "type": "string"} for key in keys]
    body = {
        "name": f"pw-settle-tmpl-{name}",
        "template_type": "device",
        "driver_id": driver,
        "vendor": "PlaywrightVendor",
        "model": kind,
        "sections": [{"name": "General", "fields": fields}],
    }
    template = pw_api(admin, "POST", "/inventory/templates", json=body).json()["id"]
    created["templates"].append(template)
    return template


def _wired_canvas(duts: list[dict]) -> dict:
    nodes = [{"id": n, "data": {"device": {"id": d["id"]}}} for n, d in zip("AB", duts)]
    data = {"layer": "L1", "isProposal": False}
    return {"nodes": nodes, "edges": [{"id": "e1", "source": "A", "target": "B", "data": data}]}


def _open_wiring_tab(page, purpose: str):
    page.goto(f"{HOST_BASE_URL}/reservations")
    row = page.locator("tr", has_text=purpose)
    expect(row).to_be_visible()
    row.click()
    dialog = page.locator("dialog[open]")
    expect(dialog).to_have_accessible_name("Reservation")
    dialog.get_by_role("button", name="Wiring", exact=True).click()
    expect(dialog.get_by_text("L1 cross-connects", exact=True)).to_be_visible()
    return dialog


@pytest.mark.timeout(240)
def test_an_ended_reservation_names_the_admin_s_step_and_then_the_settled_row(pw_page):
    pw_login(pw_page)
    suffix = uuid.uuid4().hex[:8]
    created: dict = {"drivers": [], "templates": [], "devices": [], "connections": []}
    reservation_id = topology_id = None

    def _rows() -> list[dict]:
        path = f"/reservations/{reservation_id}/wiring-status"
        return pw_api(pw_page, "GET", path).json()["connections"]

    try:
        l1 = _seed(pw_page, created, f"l1-{suffix}", "Layer 1 Switch", _mock_l1_tarball())
        management = _seed(pw_page, created, f"dut-{suffix}", "Management", _dut_driver_tarball())
        switch = _device(pw_page, f"pw-settle-sw-{suffix}", l1)
        created["devices"].append(switch["id"])
        duts = [_device(pw_page, f"pw-settle-dut-{n}-{suffix}", management) for n in "ab"]
        created["devices"].extend(dut["id"] for dut in duts)
        for dut, port in zip(duts, ("p1", "p2"), strict=True):
            cable = {"device_a_id": dut["id"], "port_a": "eth0", "connection_type": "L1"}
            cable |= {"device_b_id": switch["id"], "port_b": port}
            made = pw_api(pw_page, "POST", "/cabling/connections", json=cable).json()
            created["connections"].append(made["id"])
        topology_id = pw_api(
            pw_page, "POST", "/cabling/topologies", json={"name": f"pw-settle-{suffix}"}
        ).json()["id"]
        canvas = {"canvas_data": _wired_canvas(duts)}
        pw_api(pw_page, "PUT", f"/cabling/topologies/{topology_id}", json=canvas)
        now = datetime.now(timezone.utc)
        purpose = f"pw-settle-{suffix}"
        booking = {
            "device_ids": [dut["id"] for dut in duts],
            "topology_id": topology_id,
            "purpose": purpose,
            "start_time": now.isoformat(),
            "end_time": (now + timedelta(hours=1)).isoformat(),
        }
        reservation_id = pw_api(pw_page, "POST", "/reservations/", json=booking).json()["id"]
        assert _poll(_rows, lambda rows: any(r["status"] == "ACTIVE" for r in rows))

        refuse = {"field_data": {"model": "test", "mock_fail_actions": "disconnect_ports"}}
        pw_api(pw_page, "PUT", f"/inventory/devices/{switch['id']}", json=refuse)
        pw_api(pw_page, "DELETE", f"/reservations/{reservation_id}")
        assert _poll(_rows, lambda rows: rows[0]["status"] == "FAILED", timeout=40)
        while created["connections"]:
            pw_api(pw_page, "DELETE", f"/cabling/connections/{created['connections'].pop()}")
        pw_api(pw_page, "DELETE", f"/inventory/devices/{switch['id']}")
        created["devices"].remove(switch["id"])
        pinned = _poll(_rows, lambda rows: rows[0]["retryable"] is False, timeout=100)
        assert pinned, "no retry tick recorded that the switch is gone"

        dialog = _open_wiring_tab(pw_page, purpose)
        expect(dialog.get_by_text("release pending", exact=True)).to_be_visible()
        expect(dialog.get_by_text(HINT)).to_be_visible()
        expect(dialog.get_by_text("re-save")).to_have_count(0)

        answer = pw_api(
            pw_page,
            "POST",
            f"/execution/reservations/{reservation_id}/wiring/l1/{pinned[0]['id']}/settle",
            json={"reason": REASON, "settle_token": pinned[0]["settle_token"]},
        ).json()
        assert (answer["outcome"], answer["allocation_check"]) == ("settled", "not_applicable")

        dialog = _open_wiring_tab(pw_page, purpose)
        expect(dialog.get_by_text("settled by hand", exact=True)).to_be_visible()
        expect(dialog.get_by_text(REASON)).to_be_visible()
        expect(dialog.get_by_text(HINT)).to_have_count(0)
    finally:
        if reservation_id:
            pw_api(pw_page, "DELETE", f"/reservations/{reservation_id}", allow_errors=True)
        if topology_id:
            pw_api(pw_page, "DELETE", f"/cabling/topologies/{topology_id}", allow_errors=True)
        for path in ("cabling/connections", "inventory/devices", "inventory/templates"):
            for item in created[path.split("/")[1]]:
                pw_api(pw_page, "DELETE", f"/{path}/{item}", allow_errors=True)
        for driver in created["drivers"]:
            pw_api(pw_page, "DELETE", f"/inventory/drivers/{driver}", allow_errors=True)
