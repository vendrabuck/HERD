"""Playwright e2e: a failed read in the Device page's information panel is shown as failed.

Issue #2192 (INV-GRP-21): the device information panel said `None` under Device Groups when
the lookup had failed, the same word as for a device in no group. The browser answers this
one request (`GET /api/inventory/device-groups/device/{id}`) with a 503 of its own, so the
panel must show `Could not load this device's groups.` with the reason and Retry. The route
is then taken away, Retry reaches the stack, and the panel shows the group the device is in.

Issue #2227 (OPS-HEALTH-12): the health badge of the same panel kept reading `...`, the
placeholder of a read that is out, once its read had failed. The same is done to that one
request (`GET /api/execution/device-health/{id}`): the panel must show `Could not load this
device's health.` with the reason and Retry, and neither the placeholder nor `Unknown`,
which is a real status. After Retry the badge shows the stack's own answer.

The device, its template, its driver, and its device group are the test's own, made through
the API and deleted in a finally, the device first.
"""

import uuid

from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, driver_tarball, log_cleanup_failure, pw_api, pw_login

WAIT_MS = 15_000
INJECTED_DETAIL = "injected by the #2192 e2e test"
FAILED_TEXT = f"Could not load this device's groups. {INJECTED_DETAIL}"
RETRY_NAME = "Retry loading this device's groups"
HEALTH_DETAIL = "injected by the #2227 e2e test"
HEALTH_FAILED_TEXT = f"Could not load this device's health. {HEALTH_DETAIL}"
HEALTH_RETRY_NAME = "Retry loading this device's health"


def _seed(page, seed: dict, suffix: str) -> None:
    """A device in a device group of its own. Each id is stored in `seed` as soon as its
    object exists, so a refused later step still leaves the earlier ones to the teardown."""
    seed["driver"] = pw_api(
        page,
        "POST",
        "/inventory/drivers",
        files={"file": ("panel-driver.tar.gz", driver_tarball(), "application/gzip")},
        data={"name": f"e2e-panel-driver-{suffix}", "connection_type": "Management"},
    ).json()["id"]
    seed["template"] = pw_api(
        page,
        "POST",
        "/inventory/templates",
        json={
            "name": f"e2e-panel-template-{suffix}",
            "template_type": "device",
            "driver_id": seed["driver"],
            "vendor": "e2e",
            "model": "panel",
            "sections": [{"name": "General", "fields": []}],
        },
    ).json()["id"]
    seed["device"] = pw_api(
        page,
        "POST",
        "/inventory/devices",
        json={
            "name": f"e2e-panel-device-{suffix}",
            "template_id": seed["template"],
            "topology_type": "PHYSICAL",
        },
    ).json()["id"]
    seed["device_group"] = pw_api(
        page, "POST", "/inventory/device-groups", json={"name": f"e2e-panel-group-{suffix}"}
    ).json()["id"]
    added = pw_api(
        page,
        "POST",
        f"/inventory/device-groups/{seed['device_group']}/devices/bulk",
        json={"device_ids": [seed["device"]]},
    ).json()
    assert added["added"] == 1, added


def _teardown(page, seed: dict) -> None:
    for kind, path in (
        ("device", "/inventory/devices/"),
        ("device_group", "/inventory/device-groups/"),
        ("template", "/inventory/templates/"),
        ("driver", "/inventory/drivers/"),
    ):
        if kind in seed:
            resp = pw_api(page, "DELETE", f"{path}{seed[kind]}", allow_errors=True)
            log_cleanup_failure(kind, seed[kind], resp)


def test_a_failed_groups_read_shows_an_error_and_retry_shows_the_group(pw_page):
    pw_login(pw_page)
    suffix = uuid.uuid4().hex[:8]
    group_name = f"e2e-panel-group-{suffix}"
    seed: dict = {}
    try:
        _seed(pw_page, seed, suffix)
        groups_url = f"/api/inventory/device-groups/device/{seed['device']}"
        refused: list[str] = []

        def refuse(route):
            refused.append(route.request.url)
            route.fulfill(status=503, json={"detail": INJECTED_DETAIL})

        pw_page.route(f"**{groups_url}", refuse)
        pw_page.goto(f"{HOST_BASE_URL}/inventory/{seed['device']}")
        section = pw_page.get_by_role("heading", name="Device Groups", exact=True).locator(
            "xpath=.."
        )
        # The alert waits for the request and for the page's one automatic retry of it.
        alert = section.get_by_role("alert")
        expect(alert).to_contain_text(FAILED_TEXT, timeout=WAIT_MS)
        assert refused, "the page never asked for the device's groups"
        expect(section.get_by_text("None", exact=True)).to_have_count(0)
        # Only this read failed: the rest of the panel and the page are there.
        expect(pw_page.get_by_text("Created by:", exact=True)).to_be_visible()

        pw_page.unroute(f"**{groups_url}", refuse)
        with pw_page.expect_response(
            lambda r: r.url.endswith(groups_url) and r.request.method == "GET"
        ) as answered:
            section.get_by_role("button", name=RETRY_NAME, exact=True).click()
        assert answered.value.status == 200, answered.value.status
        expect(section.get_by_text(group_name, exact=True)).to_be_visible(timeout=WAIT_MS)
        expect(alert).to_have_count(0)
        expect(section.get_by_text("None", exact=True)).to_have_count(0)
    finally:
        _teardown(pw_page, seed)


def test_a_failed_health_read_shows_an_error_and_retry_shows_the_badge(pw_page):
    pw_login(pw_page)
    seed: dict = {}
    try:
        _seed(pw_page, seed, uuid.uuid4().hex[:8])
        health_url = f"/api/execution/device-health/{seed['device']}"
        refused: list[str] = []

        def refuse(route):
            refused.append(route.request.url)
            route.fulfill(status=503, json={"detail": HEALTH_DETAIL})

        pw_page.route(f"**{health_url}", refuse)
        pw_page.goto(f"{HOST_BASE_URL}/inventory/{seed['device']}")
        section = pw_page.get_by_role("heading", name="Health", exact=True).locator("xpath=..")
        # The alert waits for the request and for the page's one automatic retry of it.
        alert = section.get_by_role("alert")
        expect(alert).to_contain_text(HEALTH_FAILED_TEXT, timeout=WAIT_MS)
        assert refused, "the page never asked for the device's health"
        expect(section.get_by_text("...", exact=True)).to_have_count(0)
        expect(section.get_by_text("Unknown", exact=True)).to_have_count(0)
        # Only this read failed: the rest of the panel and the page are there.
        expect(pw_page.get_by_text("Created by:", exact=True)).to_be_visible()

        pw_page.unroute(f"**{health_url}", refuse)
        with pw_page.expect_response(
            lambda r: r.url.endswith(health_url) and r.request.method == "GET"
        ) as answered:
            section.get_by_role("button", name=HEALTH_RETRY_NAME, exact=True).click()
        assert answered.value.status == 200, answered.value.status
        # Never polled: the device has no poll interval, so its status is UNKNOWN.
        badge = section.get_by_text("Unknown", exact=True)
        expect(badge).to_be_visible(timeout=WAIT_MS)
        expect(badge).to_have_attribute("title", "Never polled")
        expect(alert).to_have_count(0)
    finally:
        _teardown(pw_page, seed)
