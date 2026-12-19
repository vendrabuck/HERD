"""Playwright e2e: a regular user reads the switch's NAME in the Wiring tab (issue #2139).

Before #2139 a row's heading came from the viewer's device-name map, the walk of
`GET /inventory/devices`, which gives a non-admin visible DUTs only; a switch is never
a DUT, so a regular user read the first 8 characters of the switch's id on every row.
The status answer now carries `switch_name` (WIRE-STATUS-11) and the tab shows it
(WIRE-STATUS-13).

Self-seeds, as the admin: a mock L1 switch (its driver and template), a bare Management
driver and template, two DUTs cabled to the switch, a user group holding a fresh
role="user" account (self-registered, as test_admin_guard_redirect_playwright.py
does; auth has no user delete, so the marker-named account persists), and a device
group granting that group the two DUTs. The regular user then draws the topology,
books the DUTs, waits for activation to wire the switch, and opens the Wiring tab from
the reservations page. Teardown follows the contract: cancel the reservation and wait
for its wiring to be released, then delete the topology, the cables, and the devices.
"""

import io
import tarfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, pw_api, pw_login

_MOCK_L1_DIR = Path(__file__).resolve().parents[2] / "drivers" / "mock_l1"

# The label the tab shows when it has no name (frontend/src/lib/deviceLabels.ts).
SWITCH_NAME_UNAVAILABLE = "Switch name unavailable"


def _mock_l1_tarball() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name in ("driver.py", "driver_metadata.json"):
            tf.add(_MOCK_L1_DIR / name, arcname=name)
    return buf.getvalue()


def _dut_driver_tarball() -> bytes:
    body = b"class Driver:\n    pass\n"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo("driver.py")
        info.size = len(body)
        tf.addfile(info, io.BytesIO(body))
    return buf.getvalue()


def _register_regular_user(suffix: str) -> tuple[str, str]:
    email = f"e2e-switchname-{suffix}@example.com"
    password = f"e2e-switchname-{suffix}-pw1!"
    with httpx.Client(verify=False, timeout=30.0) as client:
        resp = client.post(
            f"{HOST_BASE_URL}/api/auth/register",
            json={"email": email, "username": f"e2e-switchname-{suffix}", "password": password},
        )
    if resp.status_code == 409:
        pytest.skip("local registration disabled (AUTH_METHOD=ldap); cannot provision a user")
    assert resp.status_code == 201, resp.text
    return email, password


def _poll(fn, predicate, *, timeout: float = 25.0, interval: float = 0.5):
    """fn() until predicate(result) holds; the result, or None on timeout."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = fn()
        if predicate(result):
            return result
        time.sleep(interval)
    return None


def _template(admin, name: str, driver_id: str, model: str) -> dict:
    return pw_api(
        admin,
        "POST",
        "/inventory/templates",
        json={
            "name": name,
            "template_type": "device",
            "driver_id": driver_id,
            "vendor": "PlaywrightVendor",
            "model": model,
            "sections": [
                {
                    "name": "General",
                    "fields": [{"key": "model", "label": "Model", "type": "string"}],
                }
            ],
        },
    ).json()


def _device(admin, name: str, template_id: str) -> dict:
    return pw_api(
        admin,
        "POST",
        "/inventory/devices",
        json={
            "name": name,
            "template_id": template_id,
            "topology_type": "PHYSICAL",
            "status": "AVAILABLE",
            "field_data": {"model": "test"},
        },
    ).json()


def test_a_regular_user_reads_the_switch_name_in_the_wiring_tab(pw_page, pw_contexts):
    admin = pw_page
    pw_login(admin)
    suffix = uuid.uuid4().hex[:8]
    email, password = _register_regular_user(suffix)

    created: dict = {"devices": [], "connections": []}
    user = None
    reservation_id = None
    try:
        # --- Seed, as the admin ---
        files = {"file": ("mock_l1.tar.gz", _mock_l1_tarball(), "application/gzip")}
        created["l1_driver"] = pw_api(
            admin,
            "POST",
            "/inventory/drivers",
            files=files,
            data={
                "name": f"pw-names-l1-{suffix}",
                "connection_type": "Layer 1 Switch",
                "description": "switch name e2e L1 driver",
            },
        ).json()["id"]
        files = {"file": ("dut.tar.gz", _dut_driver_tarball(), "application/gzip")}
        created["dut_driver"] = pw_api(
            admin,
            "POST",
            "/inventory/drivers",
            files=files,
            data={
                "name": f"pw-names-dut-{suffix}",
                "connection_type": "Management",
                "description": "switch name e2e DUT driver",
            },
        ).json()["id"]
        created["l1_template"] = _template(
            admin, f"pw-names-l1-tmpl-{suffix}", created["l1_driver"], "MockL1Switch"
        )["id"]
        created["dut_template"] = _template(
            admin, f"pw-names-dut-tmpl-{suffix}", created["dut_driver"], "DUT"
        )["id"]
        switch = _device(admin, f"pw-names-core-sw-{suffix}", created["l1_template"])
        created["devices"].append(switch["id"])
        duts = []
        for side in ("a", "b"):
            dut = _device(admin, f"pw-names-dut-{side}-{suffix}", created["dut_template"])
            created["devices"].append(dut["id"])
            duts.append(dut)
        for dut, port in zip(duts, ("p1", "p2"), strict=True):
            created["connections"].append(
                pw_api(
                    admin,
                    "POST",
                    "/cabling/connections",
                    json={
                        "device_a_id": dut["id"],
                        "port_a": "eth0",
                        "device_b_id": switch["id"],
                        "port_b": port,
                        "connection_type": "L1",
                    },
                ).json()["id"]
            )

        # --- The regular user, shown the two DUTs and not the switch ---
        user = pw_contexts.new(ignore_https_errors=True).new_page()
        pw_login(user, email, password)
        me = pw_api(user, "GET", "/auth/me").json()
        assert me["role"] == "user"
        created["user_group"] = pw_api(
            admin,
            "POST",
            "/auth/groups",
            json={"name": f"pw-names-ug-{suffix}", "description": "e2e"},
        ).json()["id"]
        pw_api(
            admin,
            "POST",
            f"/auth/groups/{created['user_group']}/members/bulk",
            json={"user_ids": [me["id"]]},
        )
        created["device_group"] = pw_api(
            admin,
            "POST",
            "/inventory/device-groups",
            json={"name": f"pw-names-dg-{suffix}", "description": "e2e"},
        ).json()["id"]
        pw_api(
            admin,
            "POST",
            f"/inventory/device-groups/{created['device_group']}/devices/bulk",
            json={"device_ids": [d["id"] for d in duts]},
        )
        pw_api(
            admin,
            "POST",
            f"/inventory/device-groups/{created['device_group']}/permissions/bulk",
            json={"user_group_ids": [created["user_group"]]},
        )
        # The user may not read the switch: its own read answers it as an unknown
        # device (INV-VIS-6), whatever the device list's paging.
        hidden = pw_api(user, "GET", f"/inventory/devices/{switch['id']}", allow_errors=True)
        assert hidden.status_code == 404, hidden.text
        assert hidden.json()["detail"] == "Device not found"

        # --- The user draws the topology and books the DUTs ---
        created["topology"] = pw_api(
            user, "POST", "/cabling/topologies", json={"name": f"pw-names-topo-{suffix}"}
        ).json()["id"]
        pw_api(
            user,
            "PUT",
            f"/cabling/topologies/{created['topology']}",
            json={
                "canvas_data": {
                    "nodes": [
                        {"id": "nA", "data": {"device": {"id": duts[0]["id"]}}},
                        {"id": "nB", "data": {"device": {"id": duts[1]["id"]}}},
                    ],
                    "edges": [
                        {
                            "id": "e1",
                            "source": "nA",
                            "target": "nB",
                            "data": {"layer": "L1", "isProposal": False},
                        }
                    ],
                }
            },
        )
        now = datetime.now(timezone.utc)
        purpose = f"pw-switch-name-{suffix}"
        reservation_id = pw_api(
            user,
            "POST",
            "/reservations/",
            json={
                "device_ids": [d["id"] for d in duts],
                "topology_id": created["topology"],
                "purpose": purpose,
                "start_time": now.isoformat(),
                "end_time": (now + timedelta(hours=1)).isoformat(),
            },
        ).json()["id"]
        wired = _poll(
            lambda: pw_api(user, "GET", f"/reservations/{reservation_id}/wiring-status").json(),
            lambda w: any(c["status"] == "ACTIVE" for c in w.get("connections", [])),
        )
        assert wired is not None, "activation never wired the switch"
        assert {c["switch_name"] for c in wired["connections"]} == {switch["name"]}

        # --- UI: the user opens the reservation's Wiring tab ---
        user.goto(f"{HOST_BASE_URL}/reservations")
        row = user.locator("tr", has_text=purpose)
        expect(row).to_be_visible()
        row.click()
        dialog = user.locator("dialog[open]")
        expect(dialog).to_have_accessible_name("Reservation")
        dialog.get_by_role("button", name="Wiring", exact=True).click()
        expect(dialog.get_by_text("L1 cross-connects", exact=True)).to_be_visible()
        expect(dialog.get_by_text(switch["name"], exact=True)).to_be_visible()
        expect(dialog.get_by_text(SWITCH_NAME_UNAVAILABLE, exact=True)).to_have_count(0)
        # No part of the switch's id is text the user reads.
        expect(dialog).not_to_contain_text(switch["id"][:8])
    finally:
        if reservation_id and user is not None:
            pw_api(user, "DELETE", f"/reservations/{reservation_id}", allow_errors=True)
            _poll(
                lambda: pw_api(
                    admin, "GET", f"/reservations/{reservation_id}/wiring-status", allow_errors=True
                ).json(),
                lambda w: all(c.get("status") == "RELEASED" for c in w.get("connections", [])),
                timeout=20.0,
            )
        if created.get("topology"):
            pw_api(admin, "DELETE", f"/cabling/topologies/{created['topology']}", allow_errors=True)
        for connection_id in created["connections"]:
            pw_api(admin, "DELETE", f"/cabling/connections/{connection_id}", allow_errors=True)
        for device_id in created["devices"]:
            pw_api(admin, "DELETE", f"/inventory/devices/{device_id}", allow_errors=True)
        for key, path in (
            ("l1_template", "/inventory/templates"),
            ("dut_template", "/inventory/templates"),
            ("l1_driver", "/inventory/drivers"),
            ("dut_driver", "/inventory/drivers"),
            ("device_group", "/inventory/device-groups"),
            ("user_group", "/auth/groups"),
        ):
            if created.get(key):
                pw_api(admin, "DELETE", f"{path}/{created[key]}", allow_errors=True)
