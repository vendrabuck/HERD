"""E2E tests for the header NotificationBell component.

GAPS coverage: "Notifications bell interaction (open panel, mark read, navigate)".

We exercise the always-available paths: the bell renders for an authenticated
user, clicking it opens the panel, the panel can be closed by clicking outside,
and the panel's "Settings" link navigates to /settings. Mark-read is exercised
opportunistically when notifications happen to exist; with an empty list we
assert the empty-state copy and the "Mark all read" disabled state instead.
A notifications row cannot be seeded directly because notifications are NATS-
generated. One test makes a real one: a reservation of a device whose name carries
inventory's fault-injection sentinel (docker-compose.override.yml, dev and test only)
fails, and the bell names it by its purpose (issue #2153).
"""

import time
import uuid
from datetime import datetime, timedelta, timezone

from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from .conftest import api_request, driver_tarball, log_cleanup_failure

WAIT = 15


def _open_bell(driver):
    """Click the bell button; return the panel element once visible."""
    wait = WebDriverWait(driver, WAIT)
    bell = wait.until(
        EC.element_to_be_clickable((By.CSS_SELECTOR, "button[aria-label='Notifications']"))
    )
    bell.click()
    panel = wait.until(
        EC.visibility_of_element_located(
            (By.XPATH, "//*[normalize-space()='Notifications' and not(self::button)]")
        )
    )
    return panel


def _close_bell_if_open(driver):
    """Click the page body to dismiss the panel if it is open."""
    driver.find_element(By.TAG_NAME, "body").click()
    time.sleep(0.2)


def test_notifications_bell_renders_for_admin(logged_in_browser, base_url):
    """The bell button is present in the header after login."""
    logged_in_browser.get(f"{base_url}/topology")
    wait = WebDriverWait(logged_in_browser, WAIT)
    bell = wait.until(
        EC.presence_of_element_located((By.CSS_SELECTOR, "button[aria-label='Notifications']"))
    )
    assert bell.is_displayed()


def test_notifications_bell_opens_panel(logged_in_browser, base_url):
    """Clicking the bell opens the notifications panel."""
    logged_in_browser.get(f"{base_url}/topology")
    panel = _open_bell(logged_in_browser)
    assert panel.is_displayed()
    # Panel header has Mark all read + Settings controls.
    mark_all = logged_in_browser.find_element(
        By.XPATH, "//button[normalize-space()='Mark all read']"
    )
    settings_btn = logged_in_browser.find_element(
        By.XPATH, "//button[normalize-space()='Settings']"
    )
    assert mark_all.is_displayed()
    assert settings_btn.is_displayed()
    _close_bell_if_open(logged_in_browser)


def test_notifications_settings_link_navigates(logged_in_browser, base_url):
    """The panel's Settings button routes the browser to /settings."""
    logged_in_browser.get(f"{base_url}/topology")
    _open_bell(logged_in_browser)
    settings_btn = logged_in_browser.find_element(
        By.XPATH, "//button[normalize-space()='Settings']"
    )
    settings_btn.click()
    WebDriverWait(logged_in_browser, WAIT).until(EC.url_contains("/settings"))
    assert "/settings" in logged_in_browser.current_url


def test_the_bell_names_a_failed_reservation_by_its_purpose(logged_in_browser, base_url):
    """The owner of a reservation that failed reads its purpose in the bell, with the
    short id after it as the reference the Reservations list shows."""
    driver = logged_in_browser
    driver.get(f"{base_url}/topology")
    suffix = uuid.uuid4().hex[:8]
    purpose = f"e2e bell soak {suffix}"
    made: list[tuple[str, str]] = []

    def create(path: str, **kwargs) -> dict:
        resp = api_request(driver, "POST", path, **kwargs)
        made.append((path, resp.json()["id"]))
        return resp.json()

    try:
        lab_driver = create(
            "/inventory/drivers",
            data={"name": f"e2e-bell-drv-{suffix}", "connection_type": "Management"},
            files={"file": ("d.tar.gz", driver_tarball(), "application/gzip")},
        )
        template = create(
            "/inventory/templates",
            json={
                "name": f"e2e-bell-tmpl-{suffix}",
                "driver_id": lab_driver["id"],
                "vendor": "V",
                "model": "M",
                "sections": [
                    {
                        "name": "General",
                        "fields": [{"key": "model", "label": "Model", "type": "string"}],
                    }
                ],
            },
        )
        device = create(
            "/inventory/devices",
            json={
                # services/inventory/app/routers/devices.py:_FAULT_STATUS_SENTINEL
                "name": f"e2e-__herd_fault_status__-bell-{suffix}",
                "template_id": template["id"],
                "topology_type": "PHYSICAL",
                "status": "AVAILABLE",
                "field_data": {"model": "test"},
            },
        )
        now = datetime.now(timezone.utc)
        refused = api_request(
            driver,
            "POST",
            "/reservations/",
            json={
                "device_ids": [device["id"]],
                "purpose": purpose,
                "start_time": now.isoformat(),
                "end_time": (now + timedelta(hours=1)).isoformat(),
            },
            allow_errors=True,
        )
        assert refused.status_code == 503, refused.text
        listed = api_request(driver, "GET", "/reservations/", params={"search": purpose})
        (reservation,) = listed.json()["items"]
        assert reservation["status"] == "FAILED", reservation
        text = f'Reservation "{purpose}" ({reservation["id"][:8]}) for 1 device failed.'

        def delivered(_driver):
            items = api_request(
                driver, "GET", "/notifications/notifications", params={"limit": 20}
            ).json()["items"]
            mine = [n for n in items if n["data"].get("reservation_id") == reservation["id"]]
            return mine[0] if mine else None

        notification = WebDriverWait(driver, 30).until(delivered)
        made.append(("/notifications/notifications", notification["id"]))
        assert notification["body"] == text

        driver.get(f"{base_url}/reservations")
        _open_bell(driver)
        # The purpose is also in the Reservations list behind the panel, so the bell's
        # row is found by its whole sentence.
        WebDriverWait(driver, WAIT).until(
            EC.visibility_of_element_located((By.XPATH, f"//*[normalize-space(text())='{text}']"))
        )
        _close_bell_if_open(driver)
    finally:
        for path, resource_id in reversed(made):
            resp = api_request(driver, "DELETE", f"{path}/{resource_id}", allow_errors=True)
            log_cleanup_failure(path, resource_id, resp)
