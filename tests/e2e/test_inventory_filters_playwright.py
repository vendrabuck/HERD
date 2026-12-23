"""Inventory page column filters (issue #842), driven in a real browser.

Self-seeding: the test uploads its own Management driver, creates two device
templates (one with a vendor and model) and three devices, all named with one
per-run token, so it runs on an unseeded stack and never skips. The search box
is set to that token first, which scopes every list to the test's own rows
whatever else lives on the stack; the Status and Template filters then compose
with it exactly as a user would.

After every filter action the test asserts BOTH the rendered rows and an API
read-back made with the IDENTICAL query parameters (same ids, same total), so a
filter that renders correctly but sends the wrong request, or the reverse, fails.

The admin's `saved_filters.inventory` preference is per-user server state shared
with every other session on the same account. The test reads the baseline first,
waits for the debounced preference PATCH that carries its final choice (a late
PATCH landing after the restore would poison the next run), and restores the
baseline in a finally block with a read-back.

A second test fails the template list in the browser and checks that a saved
Template filter outlives it (issue #2226).
"""

import re
import uuid
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.sync_api import expect

from .conftest import (
    HOST_BASE_URL,
    driver_tarball,
    log_cleanup_failure,
    pw_api,
    pw_login,
    pw_prefs_patch_carries,
    pw_refuse_preference_writes,
)


def _is_list_request(response, expected: dict[str, str]) -> bool:
    """True for the page's own paginated list GET carrying exactly `expected` filters."""
    if response.request.method != "GET":
        return False
    parsed = urlparse(response.url)
    if not parsed.path.endswith("/api/inventory/devices"):
        return False
    params = {k: v[0] for k, v in parse_qs(parsed.query).items()}
    if params.pop("limit", None) != "50" or params.pop("skip", None) != "0":
        return False
    return params == expected


def _read_inventory_pref(page) -> dict:
    resp = pw_api(page, "GET", "/user-profile/preferences")
    return resp.json().get("saved_filters", {}).get("inventory") or {}


def test_inventory_status_and_template_filters(pw_page):
    pw_login(pw_page)
    token = uuid.uuid4().hex[:10]
    vendor = f"E2EVendor{token}"
    model = f"M{token}"

    driver_id: str | None = None
    template_ids: list[str] = []
    device_ids: list[str] = []
    baseline: dict = {}
    baseline_read = False

    try:
        driver = pw_api(
            pw_page,
            "POST",
            "/inventory/drivers",
            files={"file": ("e2e-filters.tar.gz", driver_tarball(), "application/gzip")},
            data={
                "name": f"e2e-inv-filters-drv-{token}",
                "connection_type": "Management",
                "description": "inventory filters e2e driver",
            },
        ).json()
        driver_id = driver["id"]

        def make_template(name: str, **extra) -> dict:
            created = pw_api(
                pw_page,
                "POST",
                "/inventory/templates",
                json={
                    "name": name,
                    "template_type": "device",
                    "driver_id": driver_id,
                    "sections": [
                        {
                            "name": "General",
                            "fields": [{"key": "model", "label": "Model", "type": "string"}],
                        }
                    ],
                    **extra,
                },
            ).json()
            template_ids.append(created["id"])
            return created

        tmpl_a = make_template(f"e2e-filters-tmpl-a-{token}", vendor=vendor, model=model)
        tmpl_b = make_template(
            f"e2e-filters-tmpl-b-{token}", vendor=f"{vendor}B", model=f"{model}B"
        )
        # An option's label holds each name, vendor, and model between U+2068
        # and U+2069 (INV-LIST-6, issue #1854).
        tmpl_a_label = f"\u2068{tmpl_a['name']}\u2069 (\u2068{vendor}\u2069 \u2068{model}\u2069)"
        tmpl_b_label = f"\u2068{tmpl_b['name']}\u2069 (\u2068{vendor}B\u2069 \u2068{model}B\u2069)"

        def make_device(suffix: str, template: dict, status: str) -> dict:
            created = pw_api(
                pw_page,
                "POST",
                "/inventory/devices",
                json={
                    "name": f"e2e-filters-{token}-{suffix}",
                    "template_id": template["id"],
                    "topology_type": "PHYSICAL",
                    "status": status,
                    "field_data": {"model": "x"},
                },
            ).json()
            device_ids.append(created["id"])
            return created

        # Never AVAILABLE: another session on the shared stack may book any
        # available device, and a booked device cannot be deleted at cleanup.
        d1 = make_device("1", tmpl_a, "MAINTENANCE")
        d2 = make_device("2", tmpl_a, "OFFLINE")
        d3 = make_device("3", tmpl_b, "MAINTENANCE")
        by_id = {d["id"]: d for d in (d1, d2, d3)}

        baseline = _read_inventory_pref(pw_page)
        baseline_read = True

        pw_page.goto(f"{HOST_BASE_URL}/inventory")
        search = pw_page.get_by_placeholder("Search devices by name...")
        status_select = pw_page.get_by_label("Status", exact=True)
        template_select = pw_page.get_by_label("Template", exact=True)

        # A baseline preference left by another session must not leak in: start
        # from the cleared state (the finally block restores the baseline). Use
        # the Filters region's control: a saved filter that matches nothing also
        # renders a second "Clear filters" in the table's empty state (issue #1070).
        pw_page.wait_for_load_state("networkidle")
        panel_clear = pw_page.get_by_role("region", name="Filters").get_by_role(
            "button", name="Clear filters"
        )
        if panel_clear.count():
            panel_clear.click()

        with pw_page.expect_response(lambda r: _is_list_request(r, {"search": token})):
            search.fill(token)

        def assert_view(expected_devices: list[dict], params: dict[str, str]) -> None:
            """Rendered rows and an API read-back with the same params must agree."""
            readback = pw_api(
                pw_page,
                "GET",
                "/inventory/devices",
                params={**params, "skip": 0, "limit": 50},
            ).json()
            assert {d["id"] for d in readback["items"]} == {d["id"] for d in expected_devices}
            assert readback["total"] == len(expected_devices)
            for device in by_id.values():
                row = pw_page.locator("tbody tr", has_text=device["name"])
                expect(row).to_have_count(1 if device in expected_devices else 0)
            expect(pw_page.get_by_role("heading", name="All Devices")).to_contain_text(
                f"({readback['total']})"
            )

        # Baseline: the search alone scopes the list to the three test devices.
        expect(pw_page.locator("tbody tr", has_text=f"e2e-filters-{token}-")).to_have_count(3)
        assert_view([d1, d2, d3], {"search": token})

        # Status filter alone.
        with pw_page.expect_response(
            lambda r: _is_list_request(r, {"search": token, "status": "OFFLINE"})
        ):
            status_select.select_option("OFFLINE")
        expect(pw_page.locator("tbody tr", has_text=d2["name"])).to_have_count(1)
        assert_view([d2], {"search": token, "status": "OFFLINE"})

        with pw_page.expect_response(
            lambda r: _is_list_request(r, {"search": token, "status": "MAINTENANCE"})
        ):
            status_select.select_option("MAINTENANCE")
        expect(pw_page.locator("tbody tr", has_text=d2["name"])).to_have_count(0)
        assert_view([d1, d3], {"search": token, "status": "MAINTENANCE"})

        # Back to All sends no status parameter.
        # A revisited filter set is served from the page's query cache with no
        # new request, so this step syncs on the rendered rows instead.
        status_select.select_option("")
        expect(pw_page.locator("tbody tr", has_text=d3["name"])).to_have_count(1)
        assert_view([d1, d2, d3], {"search": token})

        # Template filter alone; the option label carries vendor and model.
        with pw_page.expect_response(
            lambda r: _is_list_request(r, {"search": token, "template_id": tmpl_a["id"]})
        ):
            template_select.select_option(label=tmpl_a_label)
        expect(pw_page.locator("tbody tr", has_text=d3["name"])).to_have_count(0)
        assert_view([d1, d2], {"search": token, "template_id": tmpl_a["id"]})

        # Both filters compose with the search.
        with pw_page.expect_response(
            lambda r: _is_list_request(
                r, {"search": token, "template_id": tmpl_a["id"], "status": "OFFLINE"}
            )
        ):
            status_select.select_option("OFFLINE")
        expect(pw_page.locator("tbody tr", has_text=d2["name"])).to_have_count(1)
        assert_view([d2], {"search": token, "template_id": tmpl_a["id"], "status": "OFFLINE"})

        # A combination that matches nothing shows the filtered-empty state.
        with pw_page.expect_response(
            lambda r: _is_list_request(
                r, {"search": token, "template_id": tmpl_b["id"], "status": "OFFLINE"}
            )
        ):
            template_select.select_option(label=tmpl_b_label)
        empty = pw_page.get_by_text("No devices match the current filters")
        expect(empty).to_be_visible()
        # Neither role's no-devices message (#1334): a filter is the reason.
        expect(pw_page.get_by_text("No devices yet.", exact=False)).to_have_count(0)
        expect(pw_page.get_by_text("No devices to show.", exact=False)).to_have_count(0)
        assert_view([], {"search": token, "template_id": tmpl_b["id"], "status": "OFFLINE"})

        # The Clear control inside the empty state resets every control.
        # The unfiltered list was fetched on first load, so it may come from cache.
        pw_page.locator("tbody").get_by_role("button", name="Clear filters").click()
        expect(search).to_have_value("")
        expect(status_select).to_have_value("")
        expect(template_select).to_have_value("")
        expect(pw_page.get_by_role("button", name="Clear filters")).to_have_count(0)

        # Final choice: persist a filter, wait for the PATCH carrying it, then
        # prove the saved object reads back and survives a reload.
        final_pref = {"search": "", "status": "AVAILABLE"}
        with pw_page.expect_response(lambda r: pw_prefs_patch_carries(r, "inventory", final_pref)):
            status_select.select_option("AVAILABLE")
        assert _read_inventory_pref(pw_page) == final_pref

        pw_page.reload()
        expect(pw_page.get_by_label("Status", exact=True)).to_have_value("AVAILABLE")
        expect(pw_page.get_by_label("Template", exact=True)).to_have_value("")
    finally:
        # The restore below must be the last preference write: refuse the page's own.
        pw_refuse_preference_writes(pw_page)
        # Dependency order: devices, then templates, then the driver.
        for device_id in device_ids:
            log_cleanup_failure(
                "device",
                device_id,
                pw_api(pw_page, "DELETE", f"/inventory/devices/{device_id}", allow_errors=True),
            )
        for template_id in template_ids:
            log_cleanup_failure(
                "template",
                template_id,
                pw_api(pw_page, "DELETE", f"/inventory/templates/{template_id}", allow_errors=True),
            )
        if driver_id is not None:
            log_cleanup_failure(
                "driver",
                driver_id,
                pw_api(pw_page, "DELETE", f"/inventory/drivers/{driver_id}", allow_errors=True),
            )
        if baseline_read:
            pw_api(
                pw_page,
                "PATCH",
                "/user-profile/preferences",
                json={"saved_filters": {"inventory": baseline}},
                allow_errors=True,
            )
            restored = _read_inventory_pref(pw_page)
            if restored != baseline:
                pytest.fail(f"inventory preference not restored: {restored!r} != {baseline!r}")


# The page's own read of the template list, which the Template filter is checked against.
TEMPLATE_LIST = re.compile(r"/api/inventory/templates\?")


def test_a_saved_template_filter_outlives_a_failed_template_list(pw_page):
    """Issue #2226: the list is shown unfiltered under the error, a Status change made
    meanwhile keeps the saved template, and the filter applies again after a Retry and
    after a reload."""
    pw_login(pw_page)
    token = uuid.uuid4().hex[:10]
    created: list[tuple[str, str]] = []
    templates = {"down": True}
    baseline = _read_inventory_pref(pw_page)

    def answer_templates(route):
        if templates["down"]:
            route.fulfill(status=503, json={"detail": "templates are down for this test"})
        else:
            route.continue_()

    def create(path: str, **kwargs) -> dict:
        body = pw_api(pw_page, "POST", path, **kwargs).json()
        created.append((path, body["id"]))
        return body

    try:
        driver = create(
            "/inventory/drivers",
            files={"file": ("e2e-kept-filter.tar.gz", driver_tarball(), "application/gzip")},
            data={
                "name": f"e2e-kept-filter-drv-{token}",
                "connection_type": "Management",
                "description": "kept template filter e2e driver",
            },
        )
        template = create(
            "/inventory/templates",
            json={
                "name": f"e2e-kept-filter-tmpl-{token}",
                "template_type": "device",
                "vendor": f"E2EVendor{token}",
                "model": f"M{token}",
                "driver_id": driver["id"],
                "sections": [
                    {
                        "name": "General",
                        "fields": [{"key": "model", "label": "Model", "type": "string"}],
                    }
                ],
            },
        )
        # Never AVAILABLE, as above: a booked device cannot be deleted at cleanup.
        device = create(
            "/inventory/devices",
            json={
                "name": f"e2e-kept-filter-{token}",
                "template_id": template["id"],
                "topology_type": "PHYSICAL",
                "status": "MAINTENANCE",
                "field_data": {"model": "x"},
            },
        )
        saved = {"search": "", "template_id": template["id"]}
        both = {"template_id": template["id"], "status": "MAINTENANCE"}
        pw_api(
            pw_page,
            "PATCH",
            "/user-profile/preferences",
            json={"saved_filters": {"inventory": saved}},
        )

        pw_page.route(TEMPLATE_LIST, answer_templates)
        with pw_page.expect_response(lambda r: _is_list_request(r, {})):
            pw_page.goto(f"{HOST_BASE_URL}/inventory")
        panel = pw_page.get_by_role("region", name="Filters")
        template_select = panel.get_by_label("Template", exact=True)
        status_select = panel.get_by_label("Status", exact=True)
        error = panel.get_by_role("alert")
        expect(error).to_contain_text("templates are down for this test")
        expect(error).to_contain_text(
            "Your saved Template filter is not applied until the templates load."
        )
        # The saved choice, not All: the preferences have arrived.
        expect(template_select).to_have_value(template["id"])

        with pw_page.expect_response(
            lambda r: pw_prefs_patch_carries(r, "inventory", {**saved, "status": "MAINTENANCE"})
        ):
            with pw_page.expect_response(lambda r: _is_list_request(r, {"status": "MAINTENANCE"})):
                status_select.select_option("MAINTENANCE")
        assert _read_inventory_pref(pw_page) == {**saved, "status": "MAINTENANCE"}

        templates["down"] = False
        with pw_page.expect_response(lambda r: _is_list_request(r, both)):
            panel.get_by_role("button", name="Retry loading templates").click()
        expect(error).to_have_count(0)
        only_row = pw_page.locator("tbody tr")
        expect(only_row).to_have_count(1)
        expect(only_row).to_contain_text(device["name"])

        with pw_page.expect_response(lambda r: _is_list_request(r, both)):
            pw_page.reload()
        expect(template_select).to_have_value(template["id"])
        expect(status_select).to_have_value("MAINTENANCE")
        expect(only_row).to_have_count(1)
        expect(only_row).to_contain_text(device["name"])
        assert _read_inventory_pref(pw_page) == {**saved, "status": "MAINTENANCE"}
    finally:
        # The restore below must be the last preference write: refuse the page's own.
        pw_refuse_preference_writes(pw_page)
        # Dependency order: the device, then its template, then the driver.
        for path, created_id in reversed(created):
            log_cleanup_failure(
                path,
                created_id,
                pw_api(pw_page, "DELETE", f"{path}/{created_id}", allow_errors=True),
            )
        pw_api(
            pw_page,
            "PATCH",
            "/user-profile/preferences",
            json={"saved_filters": {"inventory": baseline}},
            allow_errors=True,
        )
        restored = _read_inventory_pref(pw_page)
        if restored != baseline:
            pytest.fail(f"inventory preference not restored: {restored!r} != {baseline!r}")
