"""Playwright e2e test for a switch on the path that does not have the VLAN (WIRE-STATUS-15).

Two devices on two switches with a third between them, which refuses create_vlan. Both ports join,
and the Wiring tab shows the switch between as failed, with its VLAN, what that means for the
reservation, and the Retry button; once the switch answers, Retry failed takes the row away with no
save. The tick may create the VLAN before the click does, which the read-back accepts. The API half
is tests/integration/test_l2_reconcile.py.

Self-seeds its drivers, templates, devices, cables, topology, and reservation with the helpers of
test_wiring_layered_playwright.py, and takes them down in the order the teardown contract asks for.
"""

import uuid
from datetime import datetime, timedelta, timezone

from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, pw_login
from .test_wiring_layered_playwright import (
    _api,
    _canvas_edge,
    _dut_driver_tarball,
    _l2_rows,
    _mock_l2_tarball,
    _poll,
)

_HINT = "on the path between the reservation's ports, and its VLAN is not there yet"


def _template(page, suffix: str, kind: str, connection_type: str, tarball: bytes) -> tuple:
    """(driver id, template id) of a driver package uploaded for this test."""
    driver = _api(
        page,
        "POST",
        "/inventory/drivers",
        files={"file": (f"{kind}.tar.gz", tarball, "application/gzip")},
        data={
            "name": f"pw-owed-{kind}-{suffix}",
            "connection_type": connection_type,
            "description": "playwright owed VLAN test driver",
        },
    ).json()
    fields = ("model", "mock_fail_actions")
    template = _api(
        page,
        "POST",
        "/inventory/templates",
        json={
            "name": f"pw-owed-{kind}-tmpl-{suffix}",
            "template_type": "device",
            "driver_id": driver["id"],
            "vendor": "PlaywrightVendor",
            "model": kind,
            "sections": [
                {
                    "name": "General",
                    "fields": [{"key": key, "label": key, "type": "string"} for key in fields],
                }
            ],
        },
    ).json()
    return driver["id"], template["id"]


def _device(page, name: str, template_id: str, refuses: str = "") -> dict:
    return _api(
        page,
        "POST",
        "/inventory/devices",
        json={
            "name": name,
            "template_id": template_id,
            "topology_type": "PHYSICAL",
            "status": "AVAILABLE",
            "field_data": {"model": "test", "mock_fail_actions": refuses},
        },
    ).json()


def test_the_wiring_tab_names_a_switch_that_lacks_the_vlan(pw_page):
    page = pw_page
    pw_login(page)
    suffix = uuid.uuid4().hex[:8]
    drivers, templates, devices, cables = [], [], [], []
    topology_id = reservation_id = None
    between = None

    def _wiring() -> dict:
        return _api(page, "GET", f"/reservations/{reservation_id}/wiring-status").json()

    def _answer_again() -> None:
        _api(
            page,
            "PUT",
            f"/inventory/devices/{between['id']}",
            json={"field_data": {"model": "test", "mock_fail_actions": ""}},
        )

    try:
        for kind, connection_type, tarball in (
            ("l2", "Layer 2 Switch", _mock_l2_tarball()),
            ("dut", "Management", _dut_driver_tarball()),
        ):
            driver_id, template_id = _template(page, suffix, kind, connection_type, tarball)
            drivers.append(driver_id)
            templates.append(template_id)
        for name, refuses in (("near", ""), ("between", "create_vlan"), ("far", "")):
            devices.append(_device(page, f"pw-owed-{name}-{suffix}", templates[0], refuses))
        for name in ("a", "b"):
            devices.append(_device(page, f"pw-owed-dut-{name}-{suffix}", templates[1]))
        near, between, far, dut_a, dut_b = devices
        for a, port_a, b, port_b in (
            (dut_a, "eth0", near, "1"),
            (near, "2", between, "1"),
            (between, "2", far, "2"),
            (dut_b, "eth0", far, "1"),
        ):
            body = {
                "device_a_id": a["id"],
                "port_a": port_a,
                "device_b_id": b["id"],
                "port_b": port_b,
                "connection_type": "L1",
            }
            cables.append(_api(page, "POST", "/cabling/connections", json=body).json()["id"])

        topology_id = _api(
            page, "POST", "/cabling/topologies", json={"name": f"pw-owed-topo-{suffix}"}
        ).json()["id"]
        empty = {"canvas_data": {"nodes": [], "edges": []}}
        _api(page, "PUT", f"/cabling/topologies/{topology_id}", json=empty)
        now = datetime.now(timezone.utc)
        purpose = f"pw-owed-vlan-{suffix}"
        reservation_id = _api(
            page,
            "POST",
            "/reservations/",
            json={
                "device_ids": [dut_a["id"], dut_b["id"]],
                "topology_id": topology_id,
                "purpose": purpose,
                "start_time": now.isoformat(),
                "end_time": (now + timedelta(hours=1)).isoformat(),
            },
        ).json()["id"]
        active = _poll(
            lambda: _api(page, "GET", f"/reservations/{reservation_id}").json(),
            lambda r: r["status"] == "ACTIVE",
        )
        assert active is not None, "reservation never activated"
        version = _api(
            page,
            "POST",
            f"/reservations/{reservation_id}/fork/save",
            json={"canvas_data": _canvas_edge(dut_a["id"], dut_b["id"])},
        ).json()["version_number"]
        wiring = _poll(
            _wiring, lambda w: w.get("last_applied_fork_version") == version, timeout=40.0
        )
        assert wiring is not None, "the save was never applied"
        (owed,) = [row for row in _l2_rows(wiring) if row["port"] is None]
        assert owed["switch_device_id"] == between["id"] and owed["status"] == "FAILED"

        page.goto(f"{HOST_BASE_URL}/reservations")
        row = page.locator("tr", has_text=purpose)
        expect(row).to_be_visible()
        row.click()
        dialog = page.locator("dialog[open]")
        dialog.get_by_role("button", name="Wiring", exact=True).click()
        line = dialog.get_by_text(f"VLAN {owed['vlan']} on this switch", exact=True)
        expect(line).to_be_visible()
        expect(dialog.get_by_text(between["name"], exact=True)).to_be_visible()
        expect(dialog.get_by_text("ACTIVE", exact=True)).to_have_count(2)
        expect(dialog.get_by_text("1 failed", exact=True)).to_be_visible()
        expect(dialog.get_by_text(_HINT)).to_be_visible()

        _answer_again()
        dialog.get_by_role("button", name="Retry failed", exact=True).click()
        expect(line).to_have_count(0, timeout=90_000)
        expect(dialog.get_by_text("1 failed", exact=True)).to_have_count(0)
        assert [r for r in _l2_rows(_wiring()) if r["port"] is None] == []
    finally:
        if between is not None:
            _answer_again()
        if reservation_id:
            _api(page, "DELETE", f"/reservations/{reservation_id}", allow_errors=True)
            _poll(_wiring, lambda w: all(r["status"] == "RELEASED" for r in _l2_rows(w)))
        for path in (
            [f"/cabling/topologies/{topology_id}"] if topology_id else [],
            [f"/cabling/connections/{cable}" for cable in cables],
            [f"/inventory/devices/{device['id']}" for device in devices],
            [f"/inventory/templates/{template}" for template in templates],
            [f"/inventory/drivers/{driver}" for driver in drivers],
        ):
            for one in path:
                _api(page, "DELETE", one, allow_errors=True)
