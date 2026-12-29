"""Playwright e2e test for the Wiring tab while a switch is being asked to join a port to its
VLAN (WIRE-STATUS-4, WIRE-STATUS-9), driven by real provisioning.

The mock L2 switch takes four seconds for each driver call. The page is opened while the
join is on the wire: the row reads CONNECTING with its VLAN, nothing on the tab says failed,
and no retry is offered. The page is left open: the row turns ACTIVE by the tab's own polling.
"""

import io
import tarfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, pw_login
from .test_wiring_failed_row_playwright import _api, _canvas_edge, _dut_driver_tarball, _poll

_MOCK_L2_DIR = Path(__file__).resolve().parents[2] / "drivers" / "mock_l2"


def _mock_l2_tarball() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name in ("driver.py", "driver_metadata.json"):
            tf.add(_MOCK_L2_DIR / name, arcname=name)
    return buf.getvalue()


def _driver_and_template(page, made, suffix, kind, connection_type, tarball, fields) -> str:
    """Upload a driver, make a template on it, and answer the template's id."""
    driver = _api(
        page,
        "POST",
        "/inventory/drivers",
        files={"file": (f"{kind}.tar.gz", tarball, "application/gzip")},
        data={
            "name": f"pw-{kind}-{suffix}",
            "connection_type": connection_type,
            "description": "playwright joining-port test driver",
        },
    ).json()
    made.append(f"/inventory/drivers/{driver['id']}")
    template = _api(
        page,
        "POST",
        "/inventory/templates",
        json={
            "name": f"pw-{kind}-tmpl-{suffix}",
            "template_type": "device",
            "driver_id": driver["id"],
            "vendor": "PlaywrightVendor",
            "model": kind,
            "sections": [
                {
                    "name": "General",
                    "fields": [{"key": k, "label": k, "type": "string"} for k in fields],
                }
            ],
        },
    ).json()
    made.append(f"/inventory/templates/{template['id']}")
    return template["id"]


def _device(page, made, name, template_id, field_data) -> str:
    device = _api(
        page,
        "POST",
        "/inventory/devices",
        json={
            "name": name,
            "template_id": template_id,
            "topology_type": "PHYSICAL",
            "status": "AVAILABLE",
            "field_data": field_data,
        },
    ).json()
    made.append(f"/inventory/devices/{device['id']}")
    return device["id"]


def test_a_port_being_joined_reads_connecting_until_the_switch_answers(pw_page):
    pw_login(pw_page)
    suffix = uuid.uuid4().hex[:8]
    # Every object made, in order; deleted newest first.
    made: list[str] = []
    reservation_id = switch = None

    def _rows() -> list[dict]:
        wiring = _api(pw_page, "GET", f"/reservations/{reservation_id}/wiring-status").json()
        return [c for c in wiring["connections"] if c["layer"] == "l2"]

    try:
        l2 = _driver_and_template(
            pw_page,
            made,
            suffix,
            "mock-l2",
            "Layer 2 Switch",
            _mock_l2_tarball(),
            ("model", "mock_sleep_ms"),
        )
        dut = _driver_and_template(
            pw_page, made, suffix, "dut", "Management", _dut_driver_tarball(), ("model",)
        )
        slow = {"model": "test", "mock_sleep_ms": "4000"}
        switch = _device(pw_page, made, f"pw-l2-sw-{suffix}", l2, slow)
        duts = [
            _device(pw_page, made, f"pw-dut-{n}-{suffix}", dut, {"model": "test"}) for n in "ab"
        ]
        for i, device in enumerate(duts, start=1):
            cable = _api(
                pw_page,
                "POST",
                "/cabling/connections",
                json={
                    "device_a_id": device,
                    "port_a": "eth0",
                    "device_b_id": switch,
                    "port_b": f"p{i}",
                    "connection_type": "L1",
                },
            ).json()
            made.append(f"/cabling/connections/{cable['id']}")
        topology = _api(
            pw_page, "POST", "/cabling/topologies", json={"name": f"pw-joining-topo-{suffix}"}
        ).json()
        made.append(f"/cabling/topologies/{topology['id']}")
        _api(
            pw_page,
            "PUT",
            f"/cabling/topologies/{topology['id']}",
            json={"canvas_data": {"nodes": [], "edges": []}},
        )
        now = datetime.now(timezone.utc)
        purpose = f"pw-joining-e2e-{suffix}"
        reservation_id = _api(
            pw_page,
            "POST",
            "/reservations/",
            json={
                "device_ids": duts,
                "topology_id": topology["id"],
                "purpose": purpose,
                "start_time": now.isoformat(),
                "end_time": (now + timedelta(hours=1)).isoformat(),
            },
        ).json()["id"]
        active = _poll(
            lambda: _api(pw_page, "GET", f"/reservations/{reservation_id}").json(),
            lambda r: r["status"] == "ACTIVE",
        )
        assert active is not None, "reservation never activated"
        pw_page.goto(f"{HOST_BASE_URL}/reservations")
        entry = pw_page.locator("tr", has_text=purpose)
        expect(entry).to_be_visible()

        _api(
            pw_page,
            "POST",
            f"/reservations/{reservation_id}/fork/save",
            json={"canvas_data": _canvas_edge(*duts)},
        )
        joining = _poll(
            _rows, lambda rows: any(r["in_progress"] for r in rows), timeout=90.0, interval=0.2
        )
        assert joining is not None, "no membership was in progress while the switch was asked"

        entry.click()
        dialog = pw_page.locator("dialog[open]")
        dialog.get_by_role("button", name="Wiring", exact=True).click()
        expect(dialog.get_by_text("CONNECTING", exact=True).first).to_be_visible()
        expect(
            dialog.get_by_text("Adding this port to the VLAN on the switch.").first
        ).to_be_visible()
        expect(dialog.get_by_text(f"VLAN {joining[0]['vlan']}").first).to_be_visible()
        expect(dialog.get_by_text("FAILED", exact=True)).to_have_count(0)
        expect(dialog.get_by_role("button", name="Retry failed", exact=True)).to_have_count(0)

        # Nothing is clicked or reloaded from here on.
        expect(dialog.get_by_text("ACTIVE", exact=True)).to_have_count(2, timeout=60000)
        expect(dialog.get_by_text("CONNECTING", exact=True)).to_have_count(0)
    finally:
        if switch:
            _api(
                pw_page,
                "PUT",
                f"/inventory/devices/{switch}",
                json={"field_data": {"model": "test"}},
                allow_errors=True,
            )
        if reservation_id:
            _api(pw_page, "DELETE", f"/reservations/{reservation_id}", allow_errors=True)
            _poll(_rows, lambda rows: all(r["status"] == "RELEASED" for r in rows), timeout=90.0)
        # The topology, then the cables, then the devices, templates, and drivers.
        for path in reversed(made):
            _api(pw_page, "DELETE", path, allow_errors=True)
