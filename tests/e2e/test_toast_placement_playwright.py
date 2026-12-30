"""Playwright e2e tests for toast placement (issues #942 and #988).

Toasts render at the bottom centre (`<Toaster position="bottom-center" />` in
frontend/src/App.tsx). At the old top-right position a toast covered the
topology editor's Save button, and because react-hot-toast pauses a toast's
timer while the pointer is over it, the pointer resting on Save after a click
kept the toast up and Save unclickable.

The invariant pinned here, at 1280x720 and 1920x1080, with one toast and with
a stack of three: no toast covers the centre point of any visible control on
the topology editor (its toolbar included) or on the inventory list scrolled to
the bottom (row actions, the filter panel, Pagination and its "Rows per page"
selector). jsdom cannot see overlap, so this measures real boxes.

Every toast comes from the page's own code path. The single toast on the editor
is a real save of a throwaway topology. The stacks of three, and every toast on
the inventory list, come from a request the test refuses through `page.route` (a 403
for a topology save, a 500 elsewhere), so the page raises its own error toast and
nothing on the shared stack changes; a save answered 500 raises the long toast of a save
that was not stored, which stays (issue #1865), and it is measured as well. The
inventory test also deletes any duplicate that slipped through, and preference writes
are refused at the network layer so no saved filter or page size is touched.

Issue #988 adds two pages whose last controls sit at the bottom centre:
`/templates/new` ("+ Add Section") and `/config` (Save, Save and Restart, Back
to login). Each is measured scrolled to its end with one toast and a stack of
three. The template toasts are the page's own client-side "Name is required"
refusal, raised with Vendor and Model filled (a device template keeps Save
disabled until both are set) and the name empty, so no request is sent; the
config toasts come from the page's own save-failure path with the settings PUT
answered 500, so no setting changes.

Needs: the editor test creates and deletes its own empty topology and needs no
seed. The config test logs in to the config UI and skips when the config
password is unrotated or differs from CONFIG_ADMIN_PASSWORD (the same rule as
test_config_playwright.py). The inventory test needs at least one device in inventory and skips on
an empty one (an unseeded stack); the seeded pass always has devices.
"""

import os
import uuid

import httpx
import pytest
from playwright.sync_api import expect

from .conftest import (
    HOST_BASE_URL,
    log_cleanup_failure,
    pw_api,
    pw_login,
    pw_refuse_preference_writes,
)

WAIT_MS = 15_000
VIEWPORTS = ((1280, 720), (1920, 1080))
TOAST_BARS = "[data-rht-toaster] [role='status']"

# Every visible control centre that lies inside a toast's box, as
# [{name, x, y, w, h}]. The toast box is the bar around the role=status
# message; the toaster container itself spans the viewport and takes no
# pointer events, so only the bars can cover anything.
_BLOCKED_CONTROLS_JS = """
() => {
  const toaster = document.querySelector('[data-rht-toaster]');
  const bars = [...document.querySelectorAll("[data-rht-toaster] [role='status']")]
    .map(s => s.parentElement.getBoundingClientRect())
    .filter(r => r.width > 0 && r.height > 0);
  const sel = 'button, a[href], input:not([type=hidden]), select, textarea, '
    + '[role=checkbox], [role=combobox], [role=tab], summary';
  const vw = window.innerWidth, vh = window.innerHeight;
  const blocked = [];
  let checked = 0;
  for (const el of document.querySelectorAll(sel)) {
    if (toaster && toaster.contains(el)) continue;
    const r = el.getBoundingClientRect();
    if (r.width === 0 || r.height === 0) continue;
    const st = getComputedStyle(el);
    if (st.visibility === 'hidden' || st.display === 'none') continue;
    const cx = r.x + r.width / 2, cy = r.y + r.height / 2;
    if (cx < 0 || cy < 0 || cx > vw || cy > vh) continue;
    checked++;
    if (bars.some(b => cx >= b.left && cx <= b.right && cy >= b.top && cy <= b.bottom)) {
      const name = (el.getAttribute('aria-label') || el.getAttribute('title')
        || el.textContent || el.tagName).trim().slice(0, 40);
      blocked.push({name, x: Math.round(r.x), y: Math.round(r.y),
        w: Math.round(r.width), h: Math.round(r.height)});
    }
  }
  return {bars: bars.length, checked, blocked};
}
"""

# Scroll every scrollable box to its end, so controls at the bottom of a long
# list (Pagination, the last row) sit where a bottom-centre toast appears.
_SCROLL_TO_END_JS = """
() => {
  for (const el of [document.scrollingElement, ...document.querySelectorAll('*')]) {
    if (el && el.scrollHeight > el.clientHeight + 1) el.scrollTop = el.scrollHeight;
  }
}
"""


def _assert_no_control_covered(page, *, toasts: int, where: str) -> None:
    expect(page.locator(TOAST_BARS)).to_have_count(toasts, timeout=WAIT_MS)
    result = page.evaluate(_BLOCKED_CONTROLS_JS)
    assert result["bars"] == toasts, result
    # Guard against a vacuous pass: the page must actually have rendered controls.
    assert result["checked"] >= 5, f"{where}: only {result['checked']} controls on screen"
    assert result["blocked"] == [], f"{where}: toast covers {result['blocked']}"


def _park_on_toast(page) -> None:
    """Rest the pointer on the newest toast so the stack holds while it is measured.

    Hover-to-pause is react-hot-toast's own behaviour and stays (issue #942);
    using it here makes the stack of three deterministic on a slow stack.
    """
    box = page.locator(TOAST_BARS).last.bounding_box()
    assert box, "toast bar has no box"
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)


def _park_off_toaster(page) -> None:
    # Left edge: every toast this file raises is a plain success or error bar,
    # which react-hot-toast caps at 350 px wide and centres, so x = 5 is outside
    # all of them at any e2e viewport. The width is not measured here, and a
    # wider custom toast (the fork save toast, about 450 px) is never raised.
    page.mouse.move(5, 400)


def _drain_toasts(page) -> None:
    _park_off_toaster(page)
    expect(page.locator(TOAST_BARS)).to_have_count(0, timeout=WAIT_MS)


@pytest.fixture
def empty_topology(pw_page):
    pw_login(pw_page)
    topo = pw_api(
        pw_page,
        "POST",
        "/cabling/topologies",
        json={"name": f"pw-toast-placement-{uuid.uuid4().hex[:8]}"},
    ).json()
    try:
        yield topo
    finally:
        resp = pw_api(pw_page, "DELETE", f"/cabling/topologies/{topo['id']}", allow_errors=True)
        if resp.status_code != 404:
            log_cleanup_failure("topology", topo["id"], resp)


def test_editor_toasts_cover_no_control_and_save_stays_clickable(pw_page, empty_topology):
    tid = empty_topology["id"]
    put_path = f"/api/cabling/topologies/{tid}"
    save = pw_page.get_by_role("button", name="Save", exact=True)

    for width, height in VIEWPORTS:
        where = f"editor {width}x{height}"
        pw_page.set_viewport_size({"width": width, "height": height})
        pw_page.goto(f"{HOST_BASE_URL}/topology/{tid}")
        expect(save).to_be_visible(timeout=WAIT_MS)

        # One real toast: a real save of the throwaway topology.
        with pw_page.expect_response(
            lambda r: r.request.method == "PUT" and r.url.endswith(put_path), timeout=WAIT_MS
        ) as first:
            save.click()
        assert first.value.status == 200
        expect(pw_page.get_by_text("Topology saved", exact=True)).to_be_visible(timeout=WAIT_MS)
        _assert_no_control_covered(pw_page, toasts=1, where=f"{where}, one toast")

        # Save is clickable while that toast is up (a covered button would
        # fail the click's hit-target check), and the pointer left resting on
        # Save does not hold the new toast: the stack drains on its own.
        with pw_page.expect_response(
            lambda r: r.request.method == "PUT" and r.url.endswith(put_path), timeout=WAIT_MS
        ) as second:
            save.click(timeout=5_000)
        assert second.value.status == 200
        expect(pw_page.locator(TOAST_BARS)).to_have_count(0, timeout=WAIT_MS)

        # A stack of three error toasts: the page's own save-failure toast,
        # with the PUT refused so the topology is not written.
        put_status = 403

        def fail_put(route):
            if route.request.method == "PUT":
                route.fulfill(status=put_status, json={"detail": "injected by the #942 e2e test"})
            else:
                route.continue_()

        pw_page.route(f"**{put_path}", fail_put)
        try:
            for _ in range(3):
                save.click(timeout=5_000)
                expect(save).to_be_enabled(timeout=WAIT_MS)
            _park_on_toast(pw_page)
            _assert_no_control_covered(pw_page, toasts=3, where=f"{where}, stack of three")
            _drain_toasts(pw_page)

            # The toast of a save that was not stored stays, so it is on screen
            # while the person works on.
            put_status = 500
            save.click(timeout=5_000)
            expect(
                pw_page.locator(TOAST_BARS).filter(has_text="did not hold this save")
            ).to_be_visible(timeout=WAIT_MS)
            _assert_no_control_covered(pw_page, toasts=1, where=f"{where}, a save not stored")
            pw_page.get_by_role("button", name="Dismiss", exact=True).click(timeout=5_000)
        finally:
            pw_page.unroute(f"**{put_path}", fail_put)
        _drain_toasts(pw_page)


def test_inventory_list_toasts_cover_no_control_at_the_bottom(pw_page):
    pw_login(pw_page)
    before = pw_api(pw_page, "GET", "/inventory/devices", params={"limit": 1}).json()
    if before["total"] == 0:
        pytest.skip("inventory has no devices to list (unseeded stack)")

    # Nothing this test does may persist a saved filter or page size; refused
    # until the context closes.
    pw_refuse_preference_writes(pw_page)

    # Duplicate ids that existed before the test, per copy name, so cleanup
    # can only ever remove a copy this test made.
    copies: dict[str, set[str]] = {}

    def copies_named(name: str) -> list[dict]:
        found = pw_api(
            pw_page, "GET", "/inventory/devices", params={"search": name, "limit": 100}
        ).json()["items"]
        return [d for d in found if d["name"] == name]

    def fail_create(route):
        if route.request.method == "POST":
            # A refusal: its toast ends by itself. After a 500 the page says that the
            # write may have been done, and that toast stays until dismissed.
            route.fulfill(status=409, json={"detail": "injected by the #942 e2e test"})
        else:
            route.continue_()

    pw_page.route("**/api/inventory/devices", fail_create)
    try:
        for width, height in VIEWPORTS:
            where = f"inventory {width}x{height}"
            pw_page.set_viewport_size({"width": width, "height": height})
            pw_page.goto(f"{HOST_BASE_URL}/inventory")
            # A saved filter that matches nothing (one leaked by another test,
            # issue #1070) would hide every row. Clear it locally through the
            # Filters region's control; the preference write it causes is
            # refused by the route above, so the saved value is untouched.
            pw_page.wait_for_load_state("networkidle")
            panel_clear = pw_page.get_by_role("region", name="Filters").get_by_role(
                "button", name="Clear filters"
            )
            if panel_clear.count():
                panel_clear.click()
            duplicate = pw_page.get_by_role("button", name="Duplicate device")
            expect(duplicate.first).to_be_visible(timeout=WAIT_MS)
            expect(pw_page.get_by_label("Rows per page", exact=True)).to_be_visible()
            target = duplicate.last
            name_cell = target.locator("xpath=ancestor::tr").locator("td.font-medium")
            copy_name = f"Copy of {name_cell.inner_text(timeout=WAIT_MS).strip()}"
            if copy_name not in copies:
                copies[copy_name] = {d["id"] for d in copies_named(copy_name)}
            pw_page.evaluate(_SCROLL_TO_END_JS)

            # The page's own duplicate-failure toast, once and then three deep.
            for count in (1, 3):
                for _ in range(count):
                    target.click(timeout=5_000)
                    pw_page.wait_for_timeout(150)
                expect(pw_page.locator(TOAST_BARS)).to_have_count(count, timeout=WAIT_MS)
                _park_on_toast(pw_page)
                pw_page.evaluate(_SCROLL_TO_END_JS)
                expect(pw_page.get_by_label("Rows per page", exact=True)).to_be_in_viewport()
                _assert_no_control_covered(
                    pw_page, toasts=count, where=f"{where}, {count} toast(s), scrolled to end"
                )
                _drain_toasts(pw_page)
    finally:
        pw_page.unroute("**/api/inventory/devices", fail_create)
        # The POST was answered 500, so no copy should exist; delete any that
        # slipped through anyway, so the shared stack never keeps one.
        for name, existing in copies.items():
            for device in copies_named(name):
                if device["id"] not in existing:
                    resp = pw_api(
                        pw_page, "DELETE", f"/inventory/devices/{device['id']}", allow_errors=True
                    )
                    log_cleanup_failure("device", device["id"], resp)


def _measure_page_end(page, trigger, *, last_control, where: str) -> None:
    """Raise one toast and then three through `trigger`, measuring at the page end."""
    for count in (1, 3):
        for _ in range(count):
            trigger()
            page.wait_for_timeout(150)
        expect(page.locator(TOAST_BARS)).to_have_count(count, timeout=WAIT_MS)
        _park_on_toast(page)
        page.evaluate(_SCROLL_TO_END_JS)
        # Not vacuous: the page's last control is on screen while measured.
        expect(last_control).to_be_in_viewport()
        _assert_no_control_covered(
            page, toasts=count, where=f"{where}, {count} toast(s), scrolled to end"
        )
        _drain_toasts(page)


def test_template_editor_toasts_cover_no_control_at_the_page_end(pw_page):
    pw_login(pw_page)
    save = pw_page.get_by_role("button", name="Save", exact=True)
    add_section = pw_page.get_by_role("button", name="+ Add Section", exact=True)

    # The page sends nothing on this path; any template POST is recorded, and
    # answered 500 so it cannot create a template even if the client-side
    # check ever regresses.
    posts: list[str] = []

    def refuse_create(route):
        if route.request.method == "POST":
            posts.append(route.request.url)
            route.fulfill(status=500, json={"detail": "injected by the #988 e2e test"})
        else:
            route.continue_()

    pw_page.route("**/api/inventory/templates", refuse_create)
    try:
        for width, height in VIEWPORTS:
            where = f"/templates/new {width}x{height}"
            pw_page.set_viewport_size({"width": width, "height": height})
            pw_page.goto(f"{HOST_BASE_URL}/templates/new")
            expect(add_section).to_be_visible(timeout=WAIT_MS)
            # A device template keeps Save disabled until Vendor and Model are
            # filled. With both filled and the name left empty, Save is enabled
            # and raises the page's own "Name is required" toast, the first
            # check in its save handler, before any request.
            pw_page.fill("#tmpl-vendor", "E2E Toast Vendor")
            pw_page.fill("#tmpl-model", "E2E Toast Model")
            expect(save).to_be_enabled(timeout=WAIT_MS)
            _measure_page_end(
                pw_page,
                lambda: save.click(timeout=5_000),
                last_control=add_section,
                where=where,
            )
    finally:
        pw_page.unroute("**/api/inventory/templates", refuse_create)
    assert posts == [], f"the template editor sent a create request: {posts}"


CONFIG_PASSWORD = os.environ.get("CONFIG_ADMIN_PASSWORD") or "admin123!"


def _config_login_or_skip(page) -> None:
    with httpx.Client(base_url=HOST_BASE_URL, verify=False, timeout=15.0) as client:
        status = client.get("/api/config/status").json()
        if not status.get("password_changed"):
            pytest.skip("config password unrotated; write surface locked (issue #256 gate)")
        if client.post("/api/config/login", json={"password": CONFIG_PASSWORD}).status_code != 200:
            pytest.skip("config password does not match CONFIG_ADMIN_PASSWORD fallback")
    page.goto(f"{HOST_BASE_URL}/config")
    page.fill("#config-password", CONFIG_PASSWORD)
    page.get_by_role("button", name="Sign in").click()


def test_config_toasts_cover_no_control_at_the_page_end(pw_page):
    _config_login_or_skip(pw_page)
    save = pw_page.get_by_role("button", name="Save", exact=True)
    back = pw_page.get_by_role("link", name="Back to login")

    def fail_save(route):
        if route.request.method == "PUT":
            # A refusal: its toast ends by itself. After a 500 the page says that the
            # write may have been done, and that toast stays until dismissed.
            route.fulfill(status=409, json={"detail": "injected by the #988 e2e test"})
        else:
            route.continue_()

    pw_page.route("**/api/config/settings", fail_save)
    try:
        for width, height in VIEWPORTS:
            where = f"/config {width}x{height}"
            pw_page.set_viewport_size({"width": width, "height": height})
            expect(save).to_be_visible(timeout=WAIT_MS)
            _measure_page_end(
                pw_page,
                lambda: save.click(timeout=5_000),
                last_control=back,
                where=where,
            )
    finally:
        pw_page.unroute("**/api/config/settings", fail_save)
