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
"""

from __future__ import annotations

import io
import os
import tarfile
import uuid
from pathlib import Path

from playwright.sync_api import expect

from .conftest import log_cleanup_failure, pw_api, pw_click_for_response, pw_login

HOST_BASE_URL = os.environ.get("E2E_HOST_BASE_URL", "https://localhost")
FRR_MGMT_DIR = Path(__file__).resolve().parents[2] / "drivers" / "frr_mgmt"
WAIT_MS = 15_000

# Texts from DevicePage.tsx (UntypedFieldValues).
LIST_HEADING = "Values with no template field"
MASK = "********"
STORED_VALUE = "e2e-value-under-a-renamed-key"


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


def _teardown(page, seed: dict) -> None:
    """Delete device, template, and driver, in that order. Each refusal is printed,
    never hidden."""
    for kind, key, path in (
        ("device", "device_id", "/inventory/devices/"),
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
