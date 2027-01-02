"""Playwright e2e test for the Wiring tab while a switch is being asked to connect a port pair,
and then to take it apart (WIRE-STATUS-4, WIRE-STEP-1), driven by real provisioning.

The mock L1 switch takes eight seconds for each driver call. The tab is opened while the connect
is on the wire: the row reads CONNECTING and turns ACTIVE with no reload. After a save that
drops the line the page is loaded again: the row reads DISCONNECTING and ends RELEASED. It never
reads as failed in between, and no retry is offered.
"""

import io
import tarfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, pw_login
from .test_wiring_failed_row_playwright import _api, _canvas_edge, _dut_driver_tarball, _poll
from .test_wiring_joining_port_playwright import _device, _driver_and_template

_MOCK_L1_DIR = Path(__file__).resolve().parents[2] / "drivers" / "mock_l1"
EMPTY = {"nodes": [], "edges": []}


def _mock_l1_tarball() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name in ("driver.py", "driver_metadata.json"):
            tf.add(_MOCK_L1_DIR / name, arcname=name)
    return buf.getvalue()


def test_a_pair_reads_as_being_changed_until_the_switch_answers(pw_page):
    pw_login(pw_page)
    suffix = uuid.uuid4().hex[:8]
    # Every object made, in order; deleted newest first.
    made: list[str] = []
    reservation_id = switch = None
    purpose = f"pw-changing-e2e-{suffix}"

    def _rows() -> list[dict]:
        wiring = _api(pw_page, "GET", f"/reservations/{reservation_id}/wiring-status").json()
        return wiring["connections"]

    def _save(canvas: dict) -> None:
        _api(
            pw_page,
            "POST",
            f"/reservations/{reservation_id}/fork/save",
            json={"canvas_data": canvas},
        )

    def _in_progress(intended: str) -> None:
        rows = _poll(
            _rows, lambda rows: any(r["in_progress"] for r in rows), timeout=90.0, interval=0.2
        )
        assert rows is not None, "no pair was in progress while the switch was asked"
        (row,) = [r for r in rows if r["in_progress"]]
        assert (row["status"], row["intended"], row["attempts"]) == ("FAILED", intended, 0), row

    def _open_wiring_tab():
        pw_page.locator("tr", has_text=purpose).click()
        dialog = pw_page.locator("dialog[open]")
        dialog.get_by_role("button", name="Wiring", exact=True).click()
        return dialog

    def _nothing_reads_as_failed(dialog) -> None:
        expect(dialog.get_by_text("FAILED", exact=True)).to_have_count(0)
        expect(dialog.get_by_text("release pending", exact=True)).to_have_count(0)
        expect(dialog.get_by_role("button", name="Retry failed", exact=True)).to_have_count(0)

    try:
        l1 = _driver_and_template(
            pw_page,
            made,
            suffix,
            "mock-l1",
            "Layer 1 Switch",
            _mock_l1_tarball(),
            ("model", "mock_sleep_ms"),
        )
        dut = _driver_and_template(
            pw_page, made, suffix, "dut", "Management", _dut_driver_tarball(), ("model",)
        )
        slow = {"model": "test", "mock_sleep_ms": "8000"}
        switch = _device(pw_page, made, f"pw-l1-sw-{suffix}", l1, slow)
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
            pw_page, "POST", "/cabling/topologies", json={"name": f"pw-changing-topo-{suffix}"}
        ).json()
        made.append(f"/cabling/topologies/{topology['id']}")
        _api(pw_page, "PUT", f"/cabling/topologies/{topology['id']}", json={"canvas_data": EMPTY})
        now = datetime.now(timezone.utc)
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
        expect(pw_page.locator("tr", has_text=purpose)).to_be_visible()

        _save(_canvas_edge(*duts))
        _in_progress("ACTIVE")
        dialog = _open_wiring_tab()
        expect(dialog.get_by_text("CONNECTING", exact=True)).to_be_visible()
        expect(dialog.get_by_text("Connecting these ports on the switch.")).to_be_visible()
        _nothing_reads_as_failed(dialog)

        # Nothing is clicked or reloaded until the switch has answered.
        expect(dialog.get_by_text("ACTIVE", exact=True)).to_have_count(1, timeout=60000)
        _save(EMPTY)
        _in_progress("RELEASED")
        # The tab stopped asking when its last row came to rest, and this save was not
        # made in the page.
        pw_page.reload()
        dialog = _open_wiring_tab()
        expect(dialog.get_by_text("DISCONNECTING", exact=True)).to_be_visible()
        expect(dialog.get_by_text("Disconnecting these ports on the switch.")).to_be_visible()
        _nothing_reads_as_failed(dialog)
        expect(dialog.get_by_text("RELEASED", exact=True)).to_have_count(1, timeout=60000)
        _nothing_reads_as_failed(dialog)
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
