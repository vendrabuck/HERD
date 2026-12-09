"""Playwright e2e test for a device's stored values with no template field (INV-DEV-17).

A device stores its field values under its template's field keys. When an admin
renames a template field, the device keeps its value under the old key, which the
template no longer defines; inventory treats such a value as password-typed
(INV-RED-4). The device page lists each such key under `Values with no template field`,
its value shown as `********`, and the edit form's Remove drops it: Save sends the field
data without it (INV-FIELD-1).

The test seeds its own world through the API and removes it in a `finally`: the
checked-in `drivers/frr_mgmt` package uploaded unchanged under a per-run name, a
Management template on it with a `password` field and a `host` text field, and one
device. It renames the template's `password` field to `admin_password` through the API,
opens the device page in the browser, checks the list, removes the key, saves, and reads
the device back through the API. Nothing seeded on the stack is touched, so the test
never skips on a seeded stack and needs no `seeded_skip_ok` marker.

The ports section shows a port's values by the same rule (INV-PORT-11, issue #1828):
the second test adds a port template with a `password` field and a port on the device,
then checks, as an admin (whose port read answers every value in clear, INV-RED-3), that
the Fields column shows the password value as `********` and the text field in clear.

Duplicate on the Inventory page leaves such keys out of the copy (INV-LIST-20, issue
#1827): a create refuses every key the template does not define. The third test renames
a field on the device template and on the port template, duplicates the device from the
Inventory page, and checks the toast that names the keys left out and the copy read back
through the API. Its preference writes are refused until the page's context closes, so
the search it types is never saved, not even by a write the page sends after the test.

A value left under a removed field keeps its stored form through a Save (INV-FIELD-9,
issue #1859): the fourth test stores `8.0` under a number field, removes the field,
saves the device from the page with the host changed, and checks that the page sent `8`
and the device still stores `8.0`.
"""

from __future__ import annotations

import io
import os
import re
import tarfile
import uuid
from pathlib import Path

from playwright.sync_api import expect

from .conftest import (
    log_cleanup_failure,
    pw_api,
    pw_click_for_response,
    pw_login,
    pw_refuse_preference_writes,
)

TOAST_BARS = "[data-rht-toaster] [role='status']"

HOST_BASE_URL = os.environ.get("E2E_HOST_BASE_URL", "https://localhost")
FRR_MGMT_DIR = Path(__file__).resolve().parents[2] / "drivers" / "frr_mgmt"
WAIT_MS = 15_000

# Texts from DevicePage.tsx (UntypedFieldValues).
LIST_HEADING = "Values with no template field"
MASK = "********"
STORED_VALUE = "e2e-value-under-a-renamed-key"
PORT_SECRET = "e2e-port-password-value"
PORT_NAME = "e2e-eth0"


def _frr_mgmt_tarball() -> bytes:
    """The checked-in drivers/frr_mgmt package, unchanged, as an upload."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name in ("driver.py", "driver_metadata.json"):
            tf.add(FRR_MGMT_DIR / name, arcname=name)
    return buf.getvalue()


def _section(password_key: str) -> list[dict]:
    return [
        {
            "name": "Access",
            "fields": [
                {"key": "host", "label": "Host", "type": "string"},
                {"key": password_key, "label": "Password", "type": "password"},
            ],
        }
    ]


def _port_section(password_key: str) -> list[dict]:
    return [
        {
            "name": "Link",
            "fields": [
                {"key": "speed", "label": "Speed", "type": "string"},
                {"key": password_key, "label": "Community", "type": "password"},
            ],
        }
    ]


def _seed_port(page, seed: dict, suffix: str, field_data: dict) -> dict:
    """Add a port template with a `password` field (`community`) and one port named
    PORT_NAME on the seeded device; record the template's id in `seed` as soon as it
    exists, so the caller's `finally` removes it."""
    port_template = pw_api(
        page,
        "POST",
        "/inventory/templates",
        json={
            "name": f"pw-untyped-port-tpl-{suffix}",
            "template_type": "port",
            "sections": _port_section("community"),
        },
    ).json()
    seed["port_template_id"] = port_template["id"]
    return pw_api(
        page,
        "POST",
        f"/inventory/devices/{seed['device_id']}/ports",
        json={"name": PORT_NAME, "template_id": port_template["id"], "field_data": field_data},
    ).json()


def _seed(page, suffix: str) -> dict:
    """Upload frr_mgmt, a Management template on it, and one device that stores a value
    under the template's `password` field. Returns the ids created so far even when a
    later step fails, so the caller's `finally` can remove what exists."""
    seed: dict = {}
    driver = pw_api(
        page,
        "POST",
        "/inventory/drivers",
        files={"file": ("frr_mgmt.tar.gz", _frr_mgmt_tarball(), "application/gzip")},
        data={
            "name": f"pw-untyped-frr-{suffix}",
            "connection_type": "Management",
            "description": "e2e: values with no template field",
        },
    ).json()
    seed["driver_id"] = driver["id"]
    template = pw_api(
        page,
        "POST",
        "/inventory/templates",
        json={
            "name": f"pw-untyped-tpl-{suffix}",
            "template_type": "device",
            "driver_id": driver["id"],
            "vendor": "FRRouting",
            "model": "E2EUntyped",
            "sections": _section("password"),
        },
    ).json()
    seed["template_id"] = template["id"]
    device = pw_api(
        page,
        "POST",
        "/inventory/devices",
        json={
            "name": f"pw-untyped-dev-{suffix}",
            "template_id": template["id"],
            "topology_type": "PHYSICAL",
            "status": "AVAILABLE",
            "field_data": {"host": "e2e-host", "password": STORED_VALUE},
        },
    ).json()
    seed["device_id"] = device["id"]
    return seed


def _delete_copies_named(page, seed: dict, copy_name: str) -> None:
    """Delete every device named `copy_name` that `seed` does not already record. A
    Duplicate whose answer the test never saw (a timeout after the create committed)
    leaves a copy only its name finds, and that copy would block the template and
    driver deletes. Each refusal is printed, never hidden."""
    resp = pw_api(
        page,
        "GET",
        "/inventory/devices",
        params={"search": copy_name, "limit": 100},
        allow_errors=True,
    )
    if resp.status_code != 200:
        log_cleanup_failure("device copy lookup", copy_name, resp)
        return
    for device in resp.json().get("items", []):
        if device.get("name") == copy_name and device.get("id") != seed.get("copy_device_id"):
            deleted = pw_api(
                page, "DELETE", f"/inventory/devices/{device['id']}", allow_errors=True
            )
            log_cleanup_failure("device copy", device["id"], deleted)


def _teardown(page, seed: dict, copy_name: str | None = None) -> None:
    """Delete the copy (looked up by `copy_name` too when given) and the device (their
    ports go with them), port template, template, and driver, in that order. Each
    refusal is printed, never hidden."""
    if copy_name is not None:
        _delete_copies_named(page, seed, copy_name)
    for kind, key, path in (
        ("device copy", "copy_device_id", "/inventory/devices/"),
        ("device", "device_id", "/inventory/devices/"),
        ("port template", "port_template_id", "/inventory/templates/"),
        ("template", "template_id", "/inventory/templates/"),
        ("driver", "driver_id", "/inventory/drivers/"),
    ):
        if key in seed:
            resp = pw_api(page, "DELETE", f"{path}{seed[key]}", allow_errors=True)
            log_cleanup_failure(kind, seed[key], resp)


def test_a_value_left_under_a_renamed_field_is_listed_masked_and_can_be_removed(pw_page):
    """INV-DEV-17 in the browser: after the template's `password` field is renamed, the
    device page lists the old key masked, never its text; Remove and Save send the field
    data without it, and the device read back no longer holds it."""
    pw_login(pw_page)
    suffix = uuid.uuid4().hex[:8]
    seed: dict = {}
    try:
        seed = _seed(pw_page, suffix)
        device_id = seed["device_id"]
        pw_api(
            pw_page,
            "PUT",
            f"/inventory/templates/{seed['template_id']}",
            json={"sections": _section("admin_password")},
        )

        pw_page.goto(f"{HOST_BASE_URL}/inventory/{device_id}")
        block = pw_page.get_by_test_id("untyped-field-values")
        expect(block.get_by_text(LIST_HEADING, exact=True)).to_be_visible(timeout=WAIT_MS)
        row = block.get_by_text("password", exact=True).locator("xpath=..")
        expect(row.get_by_text(MASK, exact=True)).to_be_visible()
        expect(pw_page.locator("body")).not_to_contain_text(STORED_VALUE)

        pw_page.get_by_role("button", name="Edit", exact=True).click()
        block.get_by_role("button", name="Remove password", exact=True).click()
        expect(block).to_have_count(0)
        response = pw_click_for_response(
            pw_page,
            pw_page.get_by_role("button", name="Save", exact=True),
            "PUT",
            f"/inventory/devices/{device_id}",
        )
        assert response.json()["field_data"] == {"host": "e2e-host"}

        stored = pw_api(pw_page, "GET", f"/inventory/devices/{device_id}").json()
        assert stored["field_data"] == {"host": "e2e-host"}
        expect(pw_page.get_by_test_id("untyped-field-values")).to_have_count(0)
    finally:
        _teardown(pw_page, seed)


def test_a_ports_password_value_is_masked_for_an_admin_like_the_devices_own(pw_page):
    """INV-PORT-11 in the browser: the admin's port read answers the port's password
    value in clear, and the ports section's Fields column still shows it as `********`,
    the device's own password field's rule, while a text field shows as stored."""
    pw_login(pw_page)
    suffix = uuid.uuid4().hex[:8]
    seed: dict = {}
    try:
        seed = _seed(pw_page, suffix)
        _seed_port(pw_page, seed, suffix, {"speed": "10G", "community": PORT_SECRET})
        answered = pw_api(pw_page, "GET", f"/inventory/devices/{seed['device_id']}/ports").json()
        # The admin's answer carries the value in clear: the page is what masks it.
        assert [p["field_data"] for p in answered] == [{"speed": "10G", "community": PORT_SECRET}]

        pw_page.goto(f"{HOST_BASE_URL}/inventory/{seed['device_id']}")
        row = pw_page.get_by_role("row").filter(has_text=PORT_NAME)
        # Each entry on its own: the stored JSON object does not keep key order.
        expect(row).to_contain_text(f"community: {MASK}", timeout=WAIT_MS)
        expect(row).to_contain_text("speed: 10G")
        body = pw_page.locator("body")
        expect(body).not_to_contain_text(PORT_SECRET)
        expect(body).not_to_contain_text(STORED_VALUE)
    finally:
        _teardown(pw_page, seed)


def _isolated(text: str) -> str:
    """`text` between U+2068 and U+2069. The page's `isolated` writes exactly this for
    text that holds no isolate control (U+2066 to U+2069) and no bidi class B or S
    separator; every name and key this module passes to it is such text."""
    return f"\u2068{text}\u2069"


def test_duplicate_leaves_out_values_under_renamed_fields_and_names_them(pw_page):
    """INV-LIST-20 in the browser: after a field is renamed on the device template and
    on the port template, Duplicate creates the copy without the values left under the
    old keys (a create refuses them, INV-FIELD-1), names those keys in a toast, and
    copies every other value, the port included."""
    pw_login(pw_page)
    suffix = uuid.uuid4().hex[:8]
    device_name = f"pw-untyped-dev-{suffix}"
    seed: dict = {}
    # Refused until the context closes, never unrouted: the search typed below
    # is saved by a debounced PATCH about 500 ms later, which can leave the page
    # after the last assertion (nightly runs 48197259884 and 48219229231).
    pw_refuse_preference_writes(pw_page)
    try:
        seed = _seed(pw_page, suffix)
        _seed_port(pw_page, seed, suffix, {"speed": "10G", "community": PORT_SECRET})
        pw_api(
            pw_page,
            "PUT",
            f"/inventory/templates/{seed['template_id']}",
            json={"sections": _section("admin_password")},
        )
        pw_api(
            pw_page,
            "PUT",
            f"/inventory/templates/{seed['port_template_id']}",
            json={"sections": _port_section("snmp_community")},
        )

        pw_page.goto(f"{HOST_BASE_URL}/inventory")
        # A saved status, template, or topology filter (one leaked by another test,
        # issue #1070) would hide the new row. Clear it locally through the Filters
        # region's control; the preference write it causes is refused by the route
        # above, so the saved value is untouched.
        pw_page.wait_for_load_state("networkidle")
        panel_clear = pw_page.get_by_role("region", name="Filters").get_by_role(
            "button", name="Clear filters"
        )
        if panel_clear.count():
            panel_clear.click()
        pw_page.get_by_placeholder("Search devices by name...").fill(device_name)
        row = pw_page.get_by_role("row").filter(has_text=device_name)
        expect(row).to_have_count(1, timeout=WAIT_MS)
        response = pw_click_for_response(
            pw_page,
            row.get_by_role("button", name="Duplicate device"),
            "POST",
            "/inventory/devices",
            status=201,
        )
        copy = response.json()
        seed["copy_device_id"] = copy["id"]
        assert copy["name"] == f"Copy of {device_name}"
        assert copy["field_data"] == {"host": "e2e-host"}

        # The toast comes after the last port create, so the ports are read after it.
        # Each port name and key is isolated between U+2068 and U+2069 (CONVENTIONS,
        # Toasts), which the page's text carries.
        expect(
            pw_page.locator(TOAST_BARS).filter(
                has_text=(
                    "Device duplicated with 1 port(s). Values with no template field were "
                    f"left out: the device: {_isolated('password')}; "
                    f"port {_isolated(PORT_NAME)}: {_isolated('community')}."
                )
            )
        ).to_be_visible(timeout=WAIT_MS)
        ports = pw_api(pw_page, "GET", f"/inventory/devices/{copy['id']}/ports").json()
        assert [(p["name"], p["field_data"]) for p in ports] == [(PORT_NAME, {"speed": "10G"})]
        expect(pw_page.locator("body")).not_to_contain_text(PORT_SECRET)
        expect(pw_page.locator("body")).not_to_contain_text(STORED_VALUE)
    finally:
        _teardown(pw_page, seed, copy_name=f"Copy of {device_name}")


def test_a_save_keeps_a_whole_float_left_under_a_removed_number_field(pw_page):
    """INV-FIELD-9 in the browser (issue #1859): a device stores `8.0` under a number
    field the template then removes. The page reads it as the number 8 and its Save
    sends `8`; inventory takes that as the stored value, so a Save that changes the
    host is accepted and the device still stores `8.0`."""
    pw_login(pw_page)
    suffix = uuid.uuid4().hex[:8]
    seed: dict = {}
    with_cores = _section("password") + [
        {"name": "Size", "fields": [{"key": "cores", "label": "Cores", "type": "number"}]}
    ]
    try:
        seed = _seed(pw_page, suffix)
        device_id = seed["device_id"]
        template_path = f"/inventory/templates/{seed['template_id']}"
        pw_api(pw_page, "PUT", template_path, json={"sections": with_cores})
        # httpx writes the float as `8.0`, which inventory stores as it came.
        stored = {"host": "e2e-host", "password": STORED_VALUE, "cores": 8.0}
        pw_api(pw_page, "PUT", f"/inventory/devices/{device_id}", json={"field_data": stored})
        pw_api(pw_page, "PUT", template_path, json={"sections": _section("password")})

        pw_page.goto(f"{HOST_BASE_URL}/inventory/{device_id}")
        block = pw_page.get_by_test_id("untyped-field-values")
        expect(block.get_by_text(LIST_HEADING, exact=True)).to_be_visible(timeout=WAIT_MS)
        pw_page.get_by_role("button", name="Edit", exact=True).click()
        pw_page.locator("#field-host").fill("e2e-host-2")
        response = pw_click_for_response(
            pw_page,
            pw_page.get_by_role("button", name="Save", exact=True),
            "PUT",
            f"/inventory/devices/{device_id}",
        )
        assert re.search(r'"cores":8[,}]', response.request.post_data or ""), (
            response.request.post_data
        )

        read = pw_api(pw_page, "GET", f"/inventory/devices/{device_id}")
        assert read.json()["field_data"] == {**stored, "host": "e2e-host-2"}
        assert '"cores":8.0' in read.text
    finally:
        _teardown(pw_page, seed)
