"""Playwright e2e: a calendar block at the end of the week is drawn inside its track (#1919).

A block is drawn at least 0.5% of the track wide (RES-CAL-5). One that starts
in the last 0.5% of the window used to be drawn from its start, so it ran past
the track's right edge: in the last 0.25% its centre lay outside the track and
the timeline gained a few pixels of horizontal scroll. Now such a block is
moved left to end at the right edge.

The test books one reservation that starts 10 minutes before the end of a
week, as the browser counts weeks (the page's `getWeekRange`: Sunday 00:00
local time), and runs an hour, so it is clamped at the week's end and drawn at
the minimum width. It opens the calendar on that week and measures the real
boxes: the block lies inside its row's track, its centre is the block itself,
and the timeline does not scroll sideways.

The window starts more than the stack's start grace ahead, so the booking is
scheduled, not started (RES-CREATE-11): created PENDING, nothing provisioned.
It is cancelled in the finally; the test makes no topology or device.
"""

import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, log_cleanup_failure, pw_api, pw_login

WAIT_MS = 15000

# docker-compose.yml's default for RESERVATION_START_GRACE_SECONDS.
START_GRACE_COMPOSE_DEFAULT = "300"

# The end of the browser's week holding `fromIso`, and how many times Next
# takes the calendar there from the week it opens on (the page's
# getWeekRange and navigate, in the browser's own time zone).
_WEEK_END_JS = """
(fromIso) => {
  const weekEnd = (d) => {
    const s = new Date(d);
    s.setDate(s.getDate() - s.getDay());
    s.setHours(0, 0, 0, 0);
    const e = new Date(s);
    e.setDate(e.getDate() + 7);
    return e;
  };
  const target = weekEnd(new Date(fromIso));
  let shown = new Date();
  let clicks = 0;
  while (weekEnd(shown) < target) {
    shown.setDate(shown.getDate() + 7);
    clicks += 1;
  }
  return { weekEndIso: target.toISOString(), clicks };
}
"""

# The block's box against its track's, whether its centre is the block, and
# whether the timeline scrolls sideways.
_GEOMETRY_JS = """
(b) => {
  // Scrolled and measured in ONE script call, so no render of the page can come
  // between the scroll and the probe of the block's centre (issue #1962).
  b.scrollIntoView({ block: "center", inline: "nearest" });
  const track = b.parentElement.getBoundingClientRect();
  const r = b.getBoundingClientRect();
  const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
  const timeline = b.closest(".overflow-x-auto");
  return {
    trackLeft: track.left,
    trackRight: track.right,
    left: r.left,
    right: r.right,
    style: b.getAttribute("style"),
    centreIsBlock: b.contains(hit),
    hit: hit ? hit.outerHTML.slice(0, 200) : "nothing",
    rect: [r.left, r.top, r.right, r.bottom],
    viewport: [window.innerWidth, window.innerHeight],
    scrollWidth: timeline.scrollWidth,
    clientWidth: timeline.clientWidth,
  };
}
"""


def test_a_block_in_the_last_minutes_of_the_week_is_drawn_inside_its_track(pw_page):
    pw_login(pw_page)
    devices = pw_api(
        pw_page, "GET", "/inventory/devices?limit=100&dut_only=true", allow_errors=True
    )
    if devices.status_code != 200:
        pytest.skip(f"cannot list devices: {devices.status_code}")
    payload = devices.json()
    items = payload.get("items", payload) if isinstance(payload, dict) else payload
    candidates = [d for d in items if d.get("status") == "AVAILABLE" and d.get("exclusive", True)]
    if not candidates:
        pytest.skip("no available exclusive devices to reserve")

    # The booking starts 10 minutes before the end of the week holding a point
    # two hours past the grace, so it starts at least 110 minutes past the grace.
    grace = int(os.getenv("RESERVATION_START_GRACE_SECONDS") or START_GRACE_COMPOSE_DEFAULT)
    after = datetime.now(timezone.utc) + timedelta(seconds=grace) + timedelta(hours=2)
    week = pw_page.evaluate(_WEEK_END_JS, after.isoformat())
    week_end = datetime.fromisoformat(week["weekEndIso"].replace("Z", "+00:00"))
    start = week_end - timedelta(minutes=10)
    end = start + timedelta(hours=1)
    purpose = f"e2e 1919 week end {uuid.uuid4().hex[:8]}"

    created = None
    try:
        resp = None
        for device in candidates[:10]:
            resp = pw_api(
                pw_page,
                "POST",
                "/reservations/",
                json={
                    "device_ids": [device["id"]],
                    "purpose": purpose,
                    "start_time": start.isoformat(),
                    "end_time": end.isoformat(),
                },
                allow_errors=True,
            )
            if resp.status_code == 201:
                created = resp.json()["id"]
                break
        if created is None:
            pytest.skip(
                f"no available device is free from {start.isoformat()} for an hour: "
                f"the last booking answered {resp.status_code} {resp.text}"
            )

        pw_page.goto(f"{HOST_BASE_URL}/reservations/calendar")
        header = pw_page.locator(
            "xpath=//button[normalize-space()='Next']/following-sibling::span[1]"
        )
        expect(header).to_be_visible(timeout=WAIT_MS)
        for _ in range(week["clicks"]):
            before = header.inner_text()
            pw_page.get_by_role("button", name="Next", exact=True).click()
            expect(header).not_to_have_text(before, timeout=WAIT_MS)

        block = pw_page.locator(f"button[title$=': {purpose}']")
        expect(block).to_be_visible(timeout=WAIT_MS)
        g = block.evaluate(_GEOMETRY_JS)

        # Drawn at the minimum width, ending at the right edge (RES-CAL-5).
        assert g["style"].startswith("left: 99.5%; width: 0.5%;"), g["style"]
        # Inside the track, up to a subpixel of layout rounding.
        assert g["left"] >= g["trackLeft"] - 0.5, g
        assert g["right"] <= g["trackRight"] + 0.5, g
        assert g["right"] >= g["trackRight"] - 1.5, g
        assert g["centreIsBlock"], (
            f"the block is covered at its centre: {g['hit']} "
            f"(block rectangle {g['rect']}, viewport {g['viewport']})"
        )
        assert g["scrollWidth"] <= g["clientWidth"], (
            f"the timeline scrolls sideways: {g['scrollWidth']} > {g['clientWidth']}"
        )
    finally:
        if created is not None:
            resp = pw_api(pw_page, "DELETE", f"/reservations/{created}", allow_errors=True)
            log_cleanup_failure("reservation", created, resp)
