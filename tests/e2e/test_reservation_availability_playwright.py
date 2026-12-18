"""Playwright e2e test: the reservation dialogs show when a booked device is free (issue #1939).

A device another reservation holds later in an ACTIVE reservation's remaining window
is free in inventory now (a future booking holds nothing until it starts, RES-HOLD-1),
so only `POST /reservations/availability` can say it is busy. The test books such a
device for a future window, then:

- opens the ACTIVE reservation's Edit devices dialog (`Edit Resources`), searches for
  the device, and sees it marked `Busy`, `free from <the booking's end>`, with no
  `Add <name>` control (RES-AVAIL-8);
- opens the create dialog from a topology holding the device (`Reserve Topology`),
  types a window that overlaps the booking, and sees the device listed under `Busy in
  this window` with the same free time (RES-AVAIL-8); it creates nothing.

Each UI verdict is read back through the API: the same availability question, asked
as the admin, answers the device busy with `free_at` equal to the booking's end.

Two more tests (issue #1971) hold the dialog's availability request in a Playwright
route, so the check is provably in flight. Opened from the editor, the create dialog
starts with its default window filled (one to five hours from now), so its first
request asks about that window with nothing typed: the dialog says it is checking, and
once the client's 15 s bound passes it shows the failed check (`The server did not
answer.`) with Retry, and Retry asks again and shows the answer. Another (issue #1968)
sets the create dialog's start to the values a datetime-local input reports while a
year is typed digit by digit (the years 2, 20, 202, then the real one), all in one
script call so each lands well inside the dialog's 300 ms pause, and sees exactly one
request to `/reservations/availability` for them, for the real year, and no failed
check.

Everything the test reads is created here through the API (`tests/e2e/editor_lab.py`:
a no-op Management driver, templates, two PHYSICAL devices with no cables), so it
never depends on, or skips for, what the stack holds. Times are typed and rendered in
the browser's own zone: the datetime-local values and the expected free time are
computed in the page (the issue #1100 trap), never on the host. Teardown cancels both
reservations, deletes the topology through the checked helper, then the lab's devices,
templates, and driver; a run leaves two CANCELLED reservation rows.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, pw_login, pw_token
from .editor_checks import wait_canvas_ready
from .editor_lab import Cleanup, Lab, StackApi, device_node

pytestmark = pytest.mark.timeout(180)

WAIT_MS = 15_000
# The frontend aborts an availability check after 15 s (AVAILABILITY_TIMEOUT_MS in
# frontend/src/api/reservations.ts); this leaves room for the render on a loaded runner.
FAILED_CHECK_WAIT_MS = 30_000
AVAILABILITY_GLOB = "**/api/reservations/availability"
CHECKING_TEXT = "Checking availability..."
NO_ANSWER_FAILURE = (
    "Could not check availability for this window. The server did not answer. "
    "You can still save; the server checks the devices when you do."
)

# The ISO instant as the browser renders a reservation time (toLocaleString in its
# zone), and as a datetime-local value with no seconds part (issue #1100).
_LOCALE_JS = "(iso) => new Date(iso).toLocaleString()"
_LOCAL_INPUT_JS = """(iso) => {
  const d = new Date(iso);
  const pad = (n) => String(n).padStart(2, '0');
  return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()) +
    'T' + pad(d.getHours()) + ':' + pad(d.getMinutes());
}"""


def _book(lab: Lab, cleanup: Cleanup, device_id: str, start: datetime, end: datetime) -> dict:
    reservation = lab.api.call(
        "POST",
        "/reservations/",
        json={
            "device_ids": [device_id],
            "purpose": lab.name(f"res-{uuid.uuid4().hex[:6]}"),
            "start_time": start.isoformat(),
            "end_time": end.isoformat(),
        },
    ).json()
    cleanup.reservation_ids.append(reservation["id"])
    return reservation


def _instant(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _availability(lab: Lab, device_id: str, start: str, end: str) -> dict:
    answer = lab.api.call(
        "POST",
        "/reservations/availability",
        json={"device_ids": [device_id], "start_time": start, "end_time": end},
    ).json()
    (entry,) = answer["devices"]
    return entry


@pytest.fixture
def booked(pw_page):
    """An ACTIVE reservation of device a for three hours, and a PENDING booking of
    device b one hour from now for one hour, inside that window."""
    pw_login(pw_page)
    token = pw_token(pw_page)
    assert token, "no access token in localStorage after the sign-in"
    lab = Lab(StackApi(token), "avail")
    cleanup = Cleanup(lab.api)
    try:
        lab.build(cables=0)
        now = datetime.now(timezone.utc)
        active = _book(lab, cleanup, lab.a.id, now, now + timedelta(hours=3))
        assert active["status"] == "ACTIVE", active["status"]
        future = _book(lab, cleanup, lab.b.id, now + timedelta(hours=1), now + timedelta(hours=2))
        assert future["status"] == "PENDING", future["status"]
        yield lab, cleanup, active, future
    finally:
        try:
            cleanup.close()
        finally:
            lab.teardown()


def test_edit_devices_shows_a_device_booked_later_in_the_window_as_busy(pw_page, booked):
    page = pw_page
    lab, _cleanup, active, future = booked
    free_from = "free from " + page.evaluate(_LOCALE_JS, future["end_time"])

    page.goto(f"{HOST_BASE_URL}/reservations")
    open_name = f"{active['id'][:8]}, open reservation: {active['purpose']}"
    page.get_by_role("button", name=open_name, exact=True).click()
    detail = page.locator("dialog[open]")
    expect(detail).to_have_accessible_name("Reservation", timeout=WAIT_MS)
    detail.get_by_role("button", name="Edit Resources", exact=True).click()

    dialog = page.locator("dialog[open]").filter(has_text="Edit Reservation Devices")
    expect(dialog).to_have_count(1, timeout=WAIT_MS)
    dialog.get_by_role("textbox", name="Search available devices", exact=True).fill(lab.b.name)
    row = dialog.locator("div").filter(has_text=lab.b.name).filter(has_text=free_from).last
    expect(row).to_be_visible(timeout=WAIT_MS)
    expect(row.get_by_text("Busy", exact=True)).to_be_visible()
    expect(dialog.get_by_role("button", name=f"Add {lab.b.name}", exact=True)).to_have_count(0)
    # The busy row is a disabled control named for the device, busy, and its free time.
    busy_name = f"{lab.b.name}: busy in this window, {free_from}"
    busy_row = dialog.get_by_role("button", name=busy_name, exact=True)
    expect(busy_row).to_have_attribute("aria-disabled", "true")

    # Read-back: the window the dialog asks about is [now, the active end).
    entry = _availability(
        lab,
        lab.b.id,
        datetime.now(timezone.utc).isoformat(),
        active["end_time"],
    )
    assert entry["free"] is False, entry
    assert _instant(entry["free_at"]) == _instant(future["end_time"]), (entry, future)
    assert "reservation_ids" not in entry  # the admin's holders sit on the runs, never here


def test_the_create_dialog_lists_a_device_booked_in_the_typed_window(pw_page, booked):
    page = pw_page
    lab, cleanup, _active, future = booked
    free_from = "free from " + page.evaluate(_LOCALE_JS, future["end_time"])
    topology_id = cleanup.topology(
        lab.name("topo"), {"nodes": [device_node("n-b", lab.b, 200, 200)], "edges": []}
    )
    # A window that starts half an hour into the booking and runs one hour.
    start_iso = (_instant(future["start_time"]) + timedelta(minutes=30)).isoformat()
    start_local = page.evaluate(_LOCAL_INPUT_JS, start_iso)
    end_local = page.evaluate(
        _LOCAL_INPUT_JS,
        (datetime.fromisoformat(start_iso) + timedelta(hours=1)).isoformat(),
    )

    page.goto(f"{HOST_BASE_URL}/topology/{topology_id}")
    wait_canvas_ready(page)
    window_start = page.evaluate("(v) => new Date(v).toISOString()", start_local)
    window_end = page.evaluate("(v) => new Date(v).toISOString()", end_local)
    page.get_by_role("button", name="Reserve Topology (1 device)", exact=True).click()
    dialog = page.locator("dialog[open]")
    expect(dialog).to_have_accessible_name("Create Reservation", timeout=WAIT_MS)

    # The form opens with its default window (one to five hours ahead), which also
    # overlaps the booking, so a busy list alone would not prove the typed window was
    # asked about. Wait for the availability answer to the typed window itself.
    def _typed_window(response) -> bool:
        request = response.request
        if request.method != "POST" or not request.url.endswith("/api/reservations/availability"):
            return False
        body = json.loads(request.post_data or "null") or {}
        return body.get("start_time") == window_start and body.get("end_time") == window_end

    with page.expect_response(_typed_window, timeout=WAIT_MS) as typed:
        dialog.locator("#res-start").fill(start_local)
        dialog.locator("#res-end").fill(end_local)
    assert typed.value.ok, typed.value.status

    busy = dialog.get_by_role("list", name="Busy in this window", exact=True)
    expect(busy.get_by_role("listitem")).to_have_count(1, timeout=WAIT_MS)
    item = busy.get_by_role("listitem")
    expect(item.get_by_text(lab.b.name, exact=True)).to_be_visible()
    expect(item.get_by_text("Busy", exact=True)).to_be_visible()
    expect(item.get_by_text(free_from, exact=True)).to_be_visible()

    # Read-back: the same question through the API.
    entry = _availability(lab, lab.b.id, window_start, window_end)
    assert entry["free"] is False, entry
    assert _instant(entry["free_at"]) == _instant(future["end_time"]), (entry, future)

    # Nothing is booked from the dialog.
    dialog.get_by_role("button", name="Cancel", exact=True).click()
    expect(page.locator("dialog[open]")).to_have_count(0, timeout=WAIT_MS)


@pytest.fixture
def reservable(pw_page):
    """A topology holding device b, which nothing books."""
    pw_login(pw_page)
    token = pw_token(pw_page)
    assert token, "no access token in localStorage after the sign-in"
    lab = Lab(StackApi(token), "avail")
    cleanup = Cleanup(lab.api)
    try:
        lab.build(cables=0)
        topology_id = cleanup.topology(
            lab.name("topo"), {"nodes": [device_node("n-b", lab.b, 200, 200)], "edges": []}
        )
        yield lab, cleanup, topology_id
    finally:
        try:
            cleanup.close()
        finally:
            lab.teardown()


def _open_create_dialog(page, topology_id: str):
    page.goto(f"{HOST_BASE_URL}/topology/{topology_id}")
    wait_canvas_ready(page)
    page.get_by_role("button", name="Reserve Topology (1 device)", exact=True).click()
    dialog = page.locator("dialog[open]")
    expect(dialog).to_have_accessible_name("Create Reservation", timeout=WAIT_MS)
    return dialog


def test_a_check_that_never_answers_is_shown_failed_with_retry(pw_page, reservable):
    page = pw_page
    _lab, _cleanup, topology_id = reservable
    held: list = []

    def hold(route):
        if route.request.method == "POST":
            held.append(route)
        else:
            route.continue_()

    page.route(AVAILABILITY_GLOB, hold)
    dialog = _open_create_dialog(page, topology_id)
    # Nothing typed: the editor's dialog opens with its default window filled,
    # and asks about it on its own.
    expect(dialog.locator("#res-start")).not_to_have_value("")
    expect(dialog.locator("#res-end")).not_to_have_value("")

    for _ in range(100):
        if held:
            break
        page.wait_for_timeout(50)
    assert len(held) == 1, f"{len(held)} availability requests held, expected 1"
    # In flight: the dialog says it is checking, and says nothing failed.
    expect(dialog.get_by_text(CHECKING_TEXT, exact=True)).to_be_visible(timeout=WAIT_MS)
    expect(dialog.get_by_text(NO_ANSWER_FAILURE, exact=True)).to_have_count(0)

    # Past the client's bound: the failed check with Retry, and Create still enabled.
    expect(dialog.get_by_text(NO_ANSWER_FAILURE, exact=True)).to_be_visible(
        timeout=FAILED_CHECK_WAIT_MS
    )
    expect(dialog.get_by_text(CHECKING_TEXT, exact=True)).to_have_count(0)
    expect(dialog.get_by_role("button", name="Create", exact=True)).to_be_enabled()

    # Retry asks again; this time the request reaches the stack and is answered.
    page.unroute(AVAILABILITY_GLOB)
    dialog.get_by_role("button", name="Retry checking availability", exact=True).click()
    free_line = dialog.get_by_text("The device is not booked in this window.", exact=True)
    expect(free_line).to_be_visible(timeout=WAIT_MS)
    expect(dialog.get_by_text(NO_ANSWER_FAILURE, exact=True)).to_have_count(0)

    dialog.get_by_role("button", name="Cancel", exact=True).click()
    expect(page.locator("dialog[open]")).to_have_count(0, timeout=WAIT_MS)


# Sets an input's value the way the browser does as each segment of a datetime-local
# field changes: through the native setter, then an `input` event, once per value, all
# in one task so every value lands inside the dialog's pause.
_SET_VALUES_JS = """([selector, values]) => {
  const input = document.querySelector(selector);
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
  for (const value of values) {
    setter.call(input, value);
    input.dispatchEvent(new Event('input', { bubbles: true }));
  }
}"""


def test_a_start_year_typed_digit_by_digit_is_asked_about_once(pw_page, reservable):
    page = pw_page
    _lab, _cleanup, topology_id = reservable
    bodies: list[dict] = []

    def record(request):
        if request.method == "POST" and request.url.endswith("/api/reservations/availability"):
            bodies.append(json.loads(request.post_data or "null"))

    page.on("request", record)
    dialog = _open_create_dialog(page, topology_id)
    # The default window (one to five hours from now) is asked about once, with
    # nothing typed.
    free_line = dialog.get_by_text("The device is not booked in this window.", exact=True)
    expect(free_line).to_be_visible(timeout=WAIT_MS)
    asked = len(bodies)
    assert asked == 1, bodies

    # A new start half an hour later, its year typed digit by digit.
    retyped = page.evaluate(
        _LOCAL_INPUT_JS,
        (datetime.now(timezone.utc) + timedelta(hours=1, minutes=30)).isoformat(),
    )
    year, rest = retyped[:4], retyped[4:]
    steps = [year[:n].rjust(4, "0") + rest for n in (1, 2, 3)] + [retyped]
    page.evaluate(_SET_VALUES_JS, ["#res-start", steps])

    expect(free_line).to_be_visible(timeout=WAIT_MS)
    # Past the pause, with room: no late request for any of the years typed through.
    page.wait_for_timeout(1500)
    expect(dialog.get_by_text("Could not check availability", exact=False)).to_have_count(0)
    retyped_iso = page.evaluate("(v) => new Date(v).toISOString()", retyped)
    assert [b["start_time"] for b in bodies[asked:]] == [retyped_iso], bodies[asked:]

    dialog.get_by_role("button", name="Cancel", exact=True).click()
    expect(page.locator("dialog[open]")).to_have_count(0, timeout=WAIT_MS)
