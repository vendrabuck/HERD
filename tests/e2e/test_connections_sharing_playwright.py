"""Playwright e2e test for sharing a switch-to-switch link on the Connections page
(ADR 0019 BB-SHARE-3, docs/specs/topology.md TOPO-SHARE-14).

Builds its own lab through the API: a device template on a seeded `Layer 2 Switch`
driver, two switches from it, and one cable between them (a chain of one cable).
Then, through the admin Connections page, it opens the `Shareable chains` list,
finds the cable's chain there, shares it on the confirmation, which must name both
switches and ports, and checks the row reads `Shared` and the cabling API says
`shared`, and that the chain list then reads `Shared` with `Make exclusive`. A
chain of one cable reads as the cable's own A to B, whichever end id sorts first.
Teardown follows the contract in docs/specs/TESTING.md: the cable first (a lone
shared trunk deletes, TOPO-SHARE-13; 204 or 404 required), then the devices through
`delete_devices_checked`, then the template (204 or 404 required). Every refusal is
collected and raised as one AssertionError, so nothing is left on the stack silently.

Sharing asks execution for the chain's unreleased wiring (TOPO-SHARE-4), so this
test needs a stack whose execution service serves that route.
"""

import uuid

import pytest
from playwright.sync_api import expect

from tests.integration._device_teardown import delete_devices_checked

from .conftest import HOST_BASE_URL, pw_api, pw_login, pw_token
from .editor_lab import StackApi


def _layer2_driver_id(page) -> str:
    drivers = pw_api(page, "GET", "/inventory/drivers", params={"skip": 0, "limit": 500}).json()
    for driver in drivers["items"]:
        if driver.get("connection_type") == "Layer 2 Switch":
            return driver["id"]
    pytest.skip("no Layer 2 Switch driver is seeded; run make seed first")


def test_share_a_switch_to_switch_cable_and_see_it_in_the_list(pw_page):
    pw_login(pw_page)
    suffix = uuid.uuid4().hex[:8]
    template_id = None
    devices: list[str] = []
    connection_id = None

    try:
        template = pw_api(
            pw_page,
            "POST",
            "/inventory/templates",
            json={
                "name": f"pw-share-l2-tmpl-{suffix}",
                "template_type": "device",
                "driver_id": _layer2_driver_id(pw_page),
                "vendor": "PlaywrightVendor",
                "model": "ShareL2",
                "sections": [
                    {
                        "name": "General",
                        "fields": [{"key": "model", "label": "Model", "type": "string"}],
                    }
                ],
            },
        ).json()
        template_id = template["id"]
        names = [f"pw-share-sw1-{suffix}", f"pw-share-sw2-{suffix}"]
        for name in names:
            device = pw_api(
                pw_page,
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
            devices.append(device["id"])
        notes = f"e2e-pw-share-{suffix}"
        connection = pw_api(
            pw_page,
            "POST",
            "/cabling/connections",
            json={
                "device_a_id": devices[0],
                "port_a": "uplink1",
                "device_b_id": devices[1],
                "port_b": "uplink2",
                "connection_type": "ethernet",
                "notes": notes,
            },
        ).json()
        connection_id = connection["id"]
        assert connection["sharing"] == "exclusive"

        pw_page.goto(f"{HOST_BASE_URL}/admin/connections")
        # The new cable sorts first (created_at DESC), so it is on page one.
        row = pw_page.locator("tr", has_text=notes)
        expect(row).to_contain_text("Exclusive")

        # The page's chain list names it as a chain that can be shared.
        pw_page.get_by_role("button", name="Shareable chains").click()
        chains = pw_page.get_by_role("list", name="Chains that can be shared")
        entry = chains.get_by_role("listitem").filter(has_text=names[0])
        expect(entry).to_contain_text(f"{names[0]} uplink1 to {names[1]} uplink2")
        expect(entry).to_contain_text("Can be shared")
        expect(entry.get_by_role("button", name="Share", exact=True)).to_be_visible()
        entry.get_by_role("button", name="Share", exact=True).click()

        dialog = pw_page.locator("dialog[open]")
        expect(dialog).to_have_accessible_name("Share chain")
        cables = dialog.get_by_role("list", name="Cables of the chain")
        expect(cables).to_contain_text(f"{names[0]} uplink1 to {names[1]} uplink2")
        expect(dialog).to_contain_text("Any number of reservations may use this chain at once.")
        dialog.get_by_role("button", name="Share chain").click()
        expect(pw_page.locator("dialog[open]")).to_have_count(0)

        # The row and the list both show it shared, and so does the API.
        expect(row).to_contain_text("Shared")
        expect(row.get_by_role("button", name="Make exclusive")).to_be_visible()
        expect(entry).not_to_contain_text("Can be shared")
        expect(entry).to_contain_text("Shared")
        expect(entry.get_by_role("button", name="Make exclusive")).to_be_visible()
        stored = pw_api(pw_page, "GET", f"/cabling/connections/{connection_id}").json()
        assert stored["sharing"] == "shared"
    finally:
        api = StackApi(pw_token(pw_page))
        refusals: list[str] = []
        if connection_id:
            refusal = api.delete(f"/cabling/connections/{connection_id}")
            if refusal:
                refusals.append(refusal)
        if devices:
            try:
                api.run_checked(delete_devices_checked, devices)
            except Exception as exc:
                refusals.append(f"devices: {exc}")
        if template_id:
            refusal = api.delete(f"/inventory/templates/{template_id}")
            if refusal:
                refusals.append(refusal)
        if refusals:
            raise AssertionError("teardown left objects behind: " + "; ".join(refusals))
