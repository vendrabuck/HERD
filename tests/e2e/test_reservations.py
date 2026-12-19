"""E2E tests for the reservations page."""

import math
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from selenium.common.exceptions import StaleElementReferenceException, TimeoutException
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from .conftest import api_request

WAIT = 15

# docker-compose.yml's default for RESERVATION_START_GRACE_SECONDS, the setting
# that decides whether a new booking starts now or is scheduled.
START_GRACE_COMPOSE_DEFAULT = "300"


def test_reservations_page_loads(logged_in_browser, base_url):
    """Reservations page renders."""
    logged_in_browser.get(f"{base_url}/reservations")
    wait = WebDriverWait(logged_in_browser, WAIT)

    # Page shows "My Reservations" tab label
    wait.until(
        EC.presence_of_element_located((By.XPATH, "//*[contains(text(), 'My Reservations')]"))
    )


@pytest.mark.empty_stack
def test_reservations_shows_content(logged_in_browser, base_url):
    """Reservations page shows table or empty state."""
    logged_in_browser.get(f"{base_url}/reservations")
    wait = WebDriverWait(logged_in_browser, WAIT)

    # Either a table with reservations or "No reservations yet"
    wait.until(
        EC.presence_of_element_located(
            (
                By.XPATH,
                "//table | //*[contains(text(), 'No reservations')]",
            )
        )
    )


def test_reservations_calendar_link(logged_in_browser, base_url):
    """Reservations page has a link to the calendar view."""
    logged_in_browser.get(f"{base_url}/reservations")
    wait = WebDriverWait(logged_in_browser, WAIT)

    calendar_link = wait.until(
        EC.presence_of_element_located((By.XPATH, "//*[contains(text(), 'Calendar')]"))
    )
    assert calendar_link.is_displayed()


def test_calendar_page_loads(logged_in_browser, base_url):
    """Calendar page renders with navigation controls."""
    logged_in_browser.get(f"{base_url}/reservations/calendar")
    wait = WebDriverWait(logged_in_browser, WAIT)

    # Calendar has Prev/Today/Next buttons and view mode toggles
    wait.until(EC.presence_of_element_located((By.XPATH, "//button[contains(text(), 'Today')]")))


def test_calendar_has_view_mode_toggles(logged_in_browser, base_url):
    """Calendar exposes day/week/month view mode buttons."""
    logged_in_browser.get(f"{base_url}/reservations/calendar")
    WebDriverWait(logged_in_browser, WAIT).until(
        EC.presence_of_element_located((By.XPATH, "//button[contains(text(), 'Today')]"))
    )
    for label in ("day", "week", "month"):
        buttons = logged_in_browser.find_elements(
            By.XPATH, f"//button[normalize-space()='{label}']"
        )
        assert buttons, f"expected '{label}' view mode button"


def test_calendar_day_view_toggles(logged_in_browser, base_url):
    """Clicking 'day' switches the header label to a single-day format.

    Issue #1148: the old check (the Today button is displayed) held in every view
    mode. The header label is read before and after: the default week label is a
    range ("Oct 5 - Oct 11, 2026"), and the day label is one date with no range.
    """
    logged_in_browser.get(f"{base_url}/reservations/calendar")
    wait = WebDriverWait(logged_in_browser, WAIT)
    wait.until(EC.presence_of_element_located((By.XPATH, "//button[contains(text(), 'Today')]")))

    header = (By.XPATH, "//button[normalize-space()='Next']/following-sibling::span[1]")
    week_label = wait.until(EC.presence_of_element_located(header)).text
    assert " - " in week_label, f"the default week view label is not a range: {week_label!r}"

    day_btn = logged_in_browser.find_element(By.XPATH, "//button[normalize-space()='day']")
    day_btn.click()

    wait.until(lambda d: d.find_element(*header).text != week_label)
    day_label = logged_in_browser.find_element(*header).text
    assert day_label and " - " not in day_label, (
        f"the day view label is not a single date: {day_label!r}"
    )


def test_calendar_today_button_clickable(logged_in_browser, base_url):
    """The Today button is present and clickable."""
    logged_in_browser.get(f"{base_url}/reservations/calendar")
    wait = WebDriverWait(logged_in_browser, WAIT)
    today = wait.until(
        EC.element_to_be_clickable((By.XPATH, "//button[normalize-space()='Today']"))
    )
    today.click()
    # Header still visible after clicking.
    assert today.is_displayed()


# Scrolls the block to the middle of the view and probes its centre in ONE
# script (issue #2137): a script runs as one task, so no render of the page can
# come between the scroll and the probe and move the block's row away. None
# when the element under the block's centre is the block or inside it, else the
# start of the covering element's markup ("nothing" when the centre is outside
# the viewport).
_COVERED_AT_CENTRE_JS = """
arguments[0].scrollIntoView({block: 'center'});
const r = arguments[0].getBoundingClientRect();
const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
if (arguments[0].contains(hit)) return null;
return hit ? hit.outerHTML.slice(0, 200) : "nothing";
"""

# The two blocks' places, read in ONE script so both come from one layout.
_TWO_BLOCKS_JS = """
const [a, b] = [arguments[0], arguments[1]];
const ra = a.getBoundingClientRect();
const rb = b.getBoundingClientRect();
return {
  sameRow: a.parentElement === b.parentElement,
  left: [ra.left, rb.left],
  top: [ra.top, rb.top],
};
"""

# The title of the label cell of the row the block is drawn in: the device's
# name once the page knows it, its id before (ReservationCalendarPage).
_ROW_LABEL_TITLE_JS = "return arguments[0].parentElement.previousElementSibling.title;"


def _calendar_block(driver, purpose, timeout=WAIT):
    """The calendar block whose title ends in this purpose (`<owner>: <purpose>`)."""
    return WebDriverWait(driver, timeout).until(
        EC.presence_of_element_located((By.XPATH, f"//button[contains(@title, ': {purpose}')]"))
    )


def _book(driver, device_id, purpose, start, end):
    return api_request(
        driver,
        "POST",
        "/reservations/",
        json={
            "device_ids": [device_id],
            "purpose": purpose,
            "start_time": start.isoformat(),
            "end_time": end.isoformat(),
        },
        allow_errors=True,
    )


def test_calendar_overlapping_blocks_are_each_visible_and_clickable(logged_in_browser, base_url):
    """Two reservations of one device over the same hour each show and each open (issue #1903).

    The first is cancelled and the second booked over the same window, so the
    device's calendar row holds two blocks over every instant of that hour. On
    the old layout the second was drawn over the first, which could then be
    neither seen nor clicked. Now each block is in its own lane: each is the
    element under its own centre, a click there opens its own reservation, and
    the two sit at different heights in the same row.

    The window starts an hour past the stack's start grace, so both bookings
    are scheduled, not started (RES-CREATE-11): each is created PENDING, with
    no device status check, no inventory write, and nothing provisioned, and
    holds only its window. The calendar opens on the browser's current week,
    so the test goes forward a week at a time until the block shows, as often
    as the window's distance needs. It measures only once the block's row is
    labelled with the device's name, the moment the row order is final (the
    rows are sorted by name, RES-CAL-6), and reads every position in the same
    script that scrolls, so no render can move a row between a scroll and a
    measurement (issue #2137). Both reservations are cancelled again in the
    finally (a second cancel of a cancelled one changes nothing); the test
    makes no topology or device, so there is nothing else to tear down.
    """
    driver = logged_in_browser
    devices = api_request(
        driver, "GET", "/inventory/devices?limit=100&dut_only=true", allow_errors=True
    )
    if devices.status_code != 200:
        pytest.skip(f"cannot list devices: {devices.status_code}")
    payload = devices.json()
    items = payload.get("items", payload) if isinstance(payload, dict) else payload
    candidates = [d for d in items if d.get("status") == "AVAILABLE" and d.get("exclusive", True)]
    if not candidates:
        pytest.skip("no available exclusive devices to reserve")

    tag = uuid.uuid4().hex[:8]
    purposes = [f"e2e 1903 first {tag}", f"e2e 1903 second {tag}"]
    # A booking is scheduled (created PENDING, provisioned later) only when its
    # start is more than the grace ahead of the service's clock; the grace has
    # no upper bound, so it is read the way compose resolves it (the
    # environment, with the repo-root .env the conftest loads, else the
    # default) and the window starts an hour past it.
    grace = int(os.getenv("RESERVATION_START_GRACE_SECONDS") or START_GRACE_COMPOSE_DEFAULT)
    ahead = timedelta(seconds=grace) + timedelta(hours=1)
    start = datetime.now(timezone.utc) + ahead
    end = start + timedelta(hours=1)
    created = []
    try:
        device_id = None
        device_name = None
        resp = None
        for device in candidates[:10]:
            resp = _book(driver, device["id"], purposes[0], start, end)
            if resp.status_code == 201:
                created.append(resp.json()["id"])
                device_id = device["id"]
                device_name = device["name"]
                break
        if device_id is None:
            pytest.skip(
                f"no available device is free from {start.isoformat()} for an hour: "
                f"the last booking answered {resp.status_code} {resp.text}"
            )

        api_request(driver, "DELETE", f"/reservations/{created[0]}")
        second = _book(driver, device_id, purposes[1], start, end)
        assert second.status_code == 201, second.text
        created.append(second.json()["id"])

        driver.get(f"{base_url}/reservations/calendar")
        WebDriverWait(driver, WAIT).until(
            EC.presence_of_element_located((By.XPATH, "//button[normalize-space()='Today']"))
        )
        # The window begins in the browser's current week or in one of the next
        # ceil(ahead / 7 days) weeks.
        weeks_ahead = math.ceil(ahead / timedelta(days=7))
        for week in range(weeks_ahead + 1):
            try:
                _calendar_block(driver, purposes[1])
                break
            except TimeoutException:
                if week == weeks_ahead:
                    raise
                driver.find_element(By.XPATH, "//button[normalize-space()='Next']").click()

        # The row order is final once the block's row carries the device's
        # name: before the device list answers, a page without RES-CAL-6 draws
        # the rows sorted by id and moves them when the names arrive.
        WebDriverWait(driver, WAIT, ignored_exceptions=[StaleElementReferenceException]).until(
            lambda d: (
                d.execute_script(_ROW_LABEL_TITLE_JS, _calendar_block(d, purposes[1]))
                == device_name
            ),
            f"the row of {purposes[1]!r} is not labelled {device_name!r}",
        )

        blocks = [_calendar_block(driver, p) for p in purposes]
        places = driver.execute_script(_TWO_BLOCKS_JS, blocks[0], blocks[1])
        assert places["sameRow"], "the two blocks are not in one device row"
        assert places["left"][0] == places["left"][1], places
        assert places["top"][0] != places["top"][1], (
            f"the two blocks are drawn at the same height: {places}"
        )

        for block, purpose in zip(blocks, purposes):
            covered = driver.execute_script(_COVERED_AT_CENTRE_JS, block)
            assert covered is None, f"the block for {purpose!r} is covered at its centre: {covered}"
            block.click()
            dialog = WebDriverWait(driver, WAIT).until(
                EC.visibility_of_element_located((By.CSS_SELECTOR, "dialog[open]"))
            )
            WebDriverWait(driver, WAIT).until(lambda d: purpose in dialog.text)
            dialog.find_element(By.CSS_SELECTOR, "button[aria-label='Close dialog']").click()
            WebDriverWait(driver, WAIT).until(
                lambda d: not d.find_elements(By.CSS_SELECTOR, "dialog[open]")
            )
    finally:
        for reservation_id in created:
            api_request(driver, "DELETE", f"/reservations/{reservation_id}", allow_errors=True)
