"""Inventory saved filters that load after mount (issues #982 and #985) or do not load
(issues #2253 and #2273), and changes of them while a save or `/auth/me` fails (issues
#2272 and #2274), in a real browser.

On a full load of /inventory the page renders before the user's preferences
arrive. A saved search that then arrives must apply to the list at once, and a
filter changed immediately afterwards must persist WITH that search. Before the
fix the loaded search went through the 300 ms search debounce, so a Status
change inside that window saved an empty search over the saved one.

The first test holds the preferences GET until the page has rendered its first,
unfiltered list, releases it, waits (polling every animation frame) for the
saved search to reach the search box, and changes Status at once. Every test
asserts on the server-side preference via an API read-back, not only on the UI.

The admin's `saved_filters.inventory` preference is per-user server state shared
with every other session on the same account, so each test reads the baseline
first, waits for the debounced preference PATCH carrying its final choice, and
restores the baseline in a finally block with a read-back. No devices are
created: the saved search is a per-run token that matches nothing.
"""

import json
import uuid
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.sync_api import expect

from .conftest import (
    HOST_BASE_URL,
    pw_api,
    pw_login,
    pw_prefs_patch_carries,
    pw_refuse_preference_writes,
)

PREFS_GLOB = "**/api/user-profile/preferences"


def _read_inventory_pref(page) -> dict:
    resp = pw_api(page, "GET", "/user-profile/preferences")
    return resp.json().get("saved_filters", {}).get("inventory") or {}


def _is_page_list_request(request) -> bool:
    """The page's own paginated device list GET (the all-names walker uses limit=500)."""
    parsed = urlparse(request.url)
    if request.method != "GET" or not parsed.path.endswith("/api/inventory/devices"):
        return False
    return parse_qs(parsed.query).get("limit") != ["500"]


def _wait_until_held(page, held: list) -> None:
    """Wait for the page's preferences GET to reach the route handler.

    The app's layout sends that GET, while the Inventory page renders its filters and
    its first list request without waiting for it, so the filters can be visible a
    moment before the GET reaches the handler. Asserting on
    `held` straight after the filters appear raced that round trip (a nightly
    failure on 2026-11-12); this polls for up to five seconds instead.
    """
    for _ in range(100):
        if held:
            return
        page.wait_for_timeout(50)
    raise AssertionError("the preferences GET was not held")


def _search_of(request) -> str | None:
    return (parse_qs(urlparse(request.url).query).get("search") or [None])[0]


def test_late_loading_saved_search_survives_an_immediate_filter_change(pw_page):
    pw_login(pw_page)
    saved_search = f"e2e-982-{uuid.uuid4().hex[:10]}"
    baseline = _read_inventory_pref(pw_page)
    held: list = []

    def hold_prefs_get(route):
        if route.request.method == "GET":
            held.append(route)
        else:
            route.continue_()

    try:
        pw_api(
            pw_page,
            "PATCH",
            "/user-profile/preferences",
            json={"saved_filters": {"inventory": {"search": saved_search}}},
        )
        assert _read_inventory_pref(pw_page) == {"search": saved_search}

        list_searches: list[str | None] = []
        pw_page.on(
            "request",
            lambda r: list_searches.append(_search_of(r)) if _is_page_list_request(r) else None,
        )

        pw_page.route(PREFS_GLOB, hold_prefs_get)
        try:
            # A full load: the page renders and sends its first list request
            # while the preferences GET is still held.
            with pw_page.expect_request(_is_page_list_request):
                pw_page.goto(f"{HOST_BASE_URL}/inventory")
            search = pw_page.get_by_placeholder("Search devices by name...")
            status_select = pw_page.get_by_label("Status", exact=True)
            expect(status_select).to_be_visible()
            expect(search).to_have_value("")
            _wait_until_held(pw_page, held)
            assert list_searches and list_searches[0] is None

            for route in held:
                route.continue_()
            # Poll every animation frame so the change below lands well inside
            # what used to be the 300 ms debounce window.
            pw_page.wait_for_function(
                "s => document.querySelector("
                "'input[placeholder=\"Search devices by name...\"]')?.value === s",
                arg=saved_search,
                polling="raf",
            )
            with pw_page.expect_response(
                lambda r: pw_prefs_patch_carries(r, "inventory", "MAINTENANCE", key="status")
            ) as patch_info:
                status_select.select_option("MAINTENANCE")
        finally:
            pw_page.unroute(PREFS_GLOB, hold_prefs_get)

        sent = json.loads(patch_info.value.request.post_data or "{}")
        assert sent["saved_filters"]["inventory"] == {
            "search": saved_search,
            "status": "MAINTENANCE",
        }
        assert _read_inventory_pref(pw_page) == {"search": saved_search, "status": "MAINTENANCE"}
        # The list itself was filtered by the saved search, not only the box.
        assert saved_search in list_searches
        expect(search).to_have_value(saved_search)
        expect(pw_page.get_by_text("No devices match the current filters")).to_be_visible()

        # The saved state survives a reload.
        pw_page.reload()
        expect(pw_page.get_by_placeholder("Search devices by name...")).to_have_value(saved_search)
        expect(pw_page.get_by_label("Status", exact=True)).to_have_value("MAINTENANCE")
    finally:
        # The restore below must be the last preference write: refuse the page's own.
        pw_refuse_preference_writes(pw_page)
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


def _is_prefs_patch(request) -> bool:
    return request.method == "PATCH" and "/user-profile/preferences" in request.url


def test_filter_change_while_preferences_load_is_held_keeps_saved_search(pw_page):
    """Issue #985: the Status change lands BEFORE the preferences GET returns.

    The page builds that write from the unloaded defaults (an empty search). No
    preference PATCH may leave the browser while the GET is held, and the one sent
    after it resolves must carry the saved search plus the changed Status.
    """
    pw_login(pw_page)
    saved_search = f"e2e-985-{uuid.uuid4().hex[:10]}"
    baseline = _read_inventory_pref(pw_page)
    held: list = []
    patches: list = []

    def hold_prefs_get(route):
        if route.request.method == "GET":
            held.append(route)
        else:
            route.continue_()

    try:
        pw_api(
            pw_page,
            "PATCH",
            "/user-profile/preferences",
            json={"saved_filters": {"inventory": {"search": saved_search}}},
        )
        assert _read_inventory_pref(pw_page) == {"search": saved_search}

        pw_page.on("request", lambda r: patches.append(r) if _is_prefs_patch(r) else None)
        pw_page.route(PREFS_GLOB, hold_prefs_get)
        try:
            with pw_page.expect_request(_is_page_list_request):
                pw_page.goto(f"{HOST_BASE_URL}/inventory")
            status_select = pw_page.get_by_label("Status", exact=True)
            expect(status_select).to_be_visible()
            _wait_until_held(pw_page, held)

            status_select.select_option("MAINTENANCE")
            # Well past the 200 ms preference debounce: a write built from the
            # unloaded state would have been sent by now.
            pw_page.wait_for_timeout(600)
            assert patches == [], "a preference PATCH left while the GET was held"

            with pw_page.expect_response(
                lambda r: pw_prefs_patch_carries(r, "inventory", "MAINTENANCE", key="status")
            ) as patch_info:
                for route in held:
                    route.continue_()
        finally:
            pw_page.unroute(PREFS_GLOB, hold_prefs_get)

        sent = json.loads(patch_info.value.request.post_data or "{}")
        assert sent["saved_filters"]["inventory"] == {
            "search": saved_search,
            "status": "MAINTENANCE",
        }
        assert _read_inventory_pref(pw_page) == {"search": saved_search, "status": "MAINTENANCE"}
        expect(pw_page.get_by_placeholder("Search devices by name...")).to_have_value(saved_search)
        expect(status_select).to_have_value("MAINTENANCE")
    finally:
        # The restore below must be the last preference write: refuse the page's own.
        pw_refuse_preference_writes(pw_page)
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


def test_filter_change_after_a_failed_preferences_read_keeps_the_saved_filters(pw_page):
    """Issue #2253: the read of the preferences fails, then the Status filter is changed.

    The page says the settings could not be loaded and works with its defaults. The
    change must not replace the saved filters on the server; once Retry reads them, it
    is saved together with every saved field, and a reload shows both. The list of
    every preference PATCH the page sent, compared at the end, is what proves that
    none left before the read succeeded.
    """
    pw_login(pw_page)
    saved = {"search": f"e2e-2253-{uuid.uuid4().hex[:10]}", "topology_type": "CLOUD"}
    both = {**saved, "status": "MAINTENANCE"}
    baseline = _read_inventory_pref(pw_page)
    preferences = {"down": True}
    patches: list = []

    def misdirect_prefs_get(route):
        # A path user-profile does not have: its own 404 is the failed read. A write
        # is never touched, so one the page should not send would reach the server.
        if route.request.method == "GET" and preferences["down"]:
            route.continue_(url=f"{HOST_BASE_URL}/api/user-profile/no-such-route-2253")
        else:
            route.continue_()

    try:
        pw_api(
            pw_page,
            "PATCH",
            "/user-profile/preferences",
            json={"saved_filters": {"inventory": saved}},
        )
        assert _read_inventory_pref(pw_page) == saved

        pw_page.on("request", lambda r: patches.append(r) if _is_prefs_patch(r) else None)
        pw_page.route(PREFS_GLOB, misdirect_prefs_get)
        pw_page.goto(f"{HOST_BASE_URL}/inventory")
        notice = pw_page.get_by_role("alert").filter(
            has_text="Could not load your saved list settings."
        )
        expect(notice).to_contain_text("Not Found")
        expect(notice).to_contain_text(
            "Changes you make now are kept for this visit and saved once your settings load."
        )
        search = pw_page.get_by_placeholder("Search devices by name...")
        status_select = pw_page.get_by_label("Status", exact=True)
        topology_select = pw_page.get_by_label("Topology", exact=True)
        expect(search).to_have_value("")

        # The page works meanwhile: the change filters the list at once.
        with pw_page.expect_response(
            lambda r: (
                _is_page_list_request(r.request)
                and parse_qs(urlparse(r.url).query).get("status") == ["MAINTENANCE"]
            )
        ):
            status_select.select_option("MAINTENANCE")
        assert _read_inventory_pref(pw_page) == saved

        preferences["down"] = False
        with pw_page.expect_response(lambda r: pw_prefs_patch_carries(r, "inventory", both)):
            notice.get_by_role("button", name="Retry loading your saved list settings").click()
        expect(notice).to_have_count(0)
        expect(search).to_have_value(saved["search"])
        expect(topology_select).to_have_value("CLOUD")
        expect(status_select).to_have_value("MAINTENANCE")
        assert _read_inventory_pref(pw_page) == both

        pw_page.reload()
        expect(search).to_have_value(saved["search"])
        expect(topology_select).to_have_value("CLOUD")
        expect(status_select).to_have_value("MAINTENANCE")
        assert _read_inventory_pref(pw_page) == both
        sent = [json.loads(r.post_data or "{}")["saved_filters"].get("inventory") for r in patches]
        assert sent == [both]
    finally:
        # The restore below must be the last preference write: refuse the page's own.
        pw_refuse_preference_writes(pw_page)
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


def test_a_search_erased_after_a_failed_preferences_read_stays_erased(pw_page):
    """Issue #2273: the read of the preferences fails, then a search is typed and erased.

    The emptied box is a choice: once Retry reads the saved filters, the box stays
    empty, the list is asked for with the other saved filter and no search, and the
    empty search is saved over the saved one. The text is erased at once, so on a
    normal host within the 300 ms before it applies; an erase that comes later saves
    `x` first and ends the same way.
    """
    pw_login(pw_page)
    saved = {"search": f"e2e-2273-{uuid.uuid4().hex[:10]}", "topology_type": "CLOUD"}
    emptied = {**saved, "search": ""}
    baseline = _read_inventory_pref(pw_page)
    preferences = {"down": True}
    patches: list = []

    def misdirect_prefs_get(route):
        # As in the test above: user-profile's own 404 is the failed read.
        if route.request.method == "GET" and preferences["down"]:
            route.continue_(url=f"{HOST_BASE_URL}/api/user-profile/no-such-route-2273")
        else:
            route.continue_()

    def asks_for_cloud_without_a_search(request) -> bool:
        return (
            _is_page_list_request(request)
            and parse_qs(urlparse(request.url).query).get("topology_type") == ["CLOUD"]
            and _search_of(request) is None
        )

    try:
        pw_api(
            pw_page,
            "PATCH",
            "/user-profile/preferences",
            json={"saved_filters": {"inventory": saved}},
        )
        assert _read_inventory_pref(pw_page) == saved

        pw_page.on("request", lambda r: patches.append(r) if _is_prefs_patch(r) else None)
        pw_page.route(PREFS_GLOB, misdirect_prefs_get)
        pw_page.goto(f"{HOST_BASE_URL}/inventory")
        notice = pw_page.get_by_role("alert").filter(
            has_text="Could not load your saved list settings."
        )
        expect(notice).to_be_visible()
        search = pw_page.get_by_placeholder("Search devices by name...")
        topology_select = pw_page.get_by_label("Topology", exact=True)
        search.fill("x")
        search.fill("")

        preferences["down"] = False
        with (
            pw_page.expect_request(asks_for_cloud_without_a_search),
            pw_page.expect_response(lambda r: pw_prefs_patch_carries(r, "inventory", emptied)),
        ):
            notice.get_by_role("button", name="Retry loading your saved list settings").click()
        expect(notice).to_have_count(0)
        expect(search).to_have_value("")
        expect(topology_select).to_have_value("CLOUD")
        assert _read_inventory_pref(pw_page) == emptied

        pw_page.reload()
        expect(topology_select).to_have_value("CLOUD")
        expect(search).to_have_value("")
        assert _read_inventory_pref(pw_page) == emptied
        sent = [json.loads(r.post_data or "{}")["saved_filters"].get("inventory") for r in patches]
        assert sent in ([emptied], [{**saved, "search": "x"}, emptied])
    finally:
        # The restore below must be the last preference write: refuse the page's own.
        pw_refuse_preference_writes(pw_page)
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


def _restore_inventory_pref(page, baseline: dict) -> None:
    """Store `baseline` again and check it; the page's own writes are refused by then."""
    pw_api(
        page,
        "PATCH",
        "/user-profile/preferences",
        json={"saved_filters": {"inventory": baseline}},
        allow_errors=True,
    )
    restored = _read_inventory_pref(page)
    if restored != baseline:
        pytest.fail(f"inventory preference not restored: {restored!r} != {baseline!r}")


def test_a_change_whose_save_failed_is_said_and_saved_by_retry(pw_page):
    """Issue #2272: the preferences are read at the second try, then the save fails.

    The Status change was made while the preferences were not read, so the page said it
    would be saved. Its save is refused once: the page says so and keeps the change, and
    Retry saves it together with every saved field.
    """
    pw_login(pw_page)
    saved = {"search": f"e2e-2272-{uuid.uuid4().hex[:10]}", "topology_type": "CLOUD"}
    both = {**saved, "status": "MAINTENANCE"}
    baseline = _read_inventory_pref(pw_page)
    down = {"GET": True, "PATCH": True}
    patches: list = []

    def misdirect_prefs(route):
        # As in the tests above, user-profile's own 404 is the failure, for a write too.
        if down.get(route.request.method):
            route.continue_(url=f"{HOST_BASE_URL}/api/user-profile/no-such-route-2272")
        else:
            route.continue_()

    try:
        pw_api(
            pw_page,
            "PATCH",
            "/user-profile/preferences",
            json={"saved_filters": {"inventory": saved}},
        )
        assert _read_inventory_pref(pw_page) == saved

        pw_page.on("request", lambda r: patches.append(r) if _is_prefs_patch(r) else None)
        pw_page.route(PREFS_GLOB, misdirect_prefs)
        pw_page.goto(f"{HOST_BASE_URL}/inventory")
        unread = pw_page.get_by_role("alert").filter(
            has_text="Could not load your saved list settings."
        )
        unsaved = pw_page.get_by_role("alert").filter(has_text="Could not save your list settings.")
        expect(unread).to_be_visible()
        status_select = pw_page.get_by_label("Status", exact=True)
        status_select.select_option("MAINTENANCE")

        down["GET"] = False
        # Playwright reports a misdirected request under the address it went to.
        with pw_page.expect_response(
            lambda r: r.request.method == "PATCH" and r.url.endswith("/no-such-route-2272")
        ):
            unread.get_by_role("button", name="Retry loading your saved list settings").click()
        expect(unsaved).to_contain_text("Not Found")
        expect(unsaved).to_contain_text("are kept for this visit but are not saved yet.")
        expect(unread).to_have_count(0)
        expect(status_select).to_have_value("MAINTENANCE")
        assert _read_inventory_pref(pw_page) == saved

        down["PATCH"] = False
        with pw_page.expect_response(
            lambda r: pw_prefs_patch_carries(r, "inventory", both) and r.status == 200
        ):
            unsaved.get_by_role("button", name="Retry saving your list settings").click()
        expect(unsaved).to_have_count(0)
        assert _read_inventory_pref(pw_page) == both

        pw_page.reload()
        expect(pw_page.get_by_placeholder("Search devices by name...")).to_have_value(
            saved["search"]
        )
        expect(status_select).to_have_value("MAINTENANCE")
        sent = [json.loads(r.post_data or "{}")["saved_filters"].get("inventory") for r in patches]
        assert sent == [both, both]
    finally:
        # The restore below must be the last preference write: refuse the page's own.
        pw_refuse_preference_writes(pw_page)
        _restore_inventory_pref(pw_page, baseline)


def test_a_filter_change_is_saved_while_auth_me_fails(pw_page):
    """Issue #2274: `/auth/me` fails, and the saved filters are read and saved all the same.

    The access token says who is signed in, so the list opens with the saved filters and a
    change of one is saved with nothing to say. `/auth/me` fails from the page's load to
    the end, which the header without the person's name shows.
    """
    pw_login(pw_page)
    saved = {"search": f"e2e-2274-{uuid.uuid4().hex[:10]}", "topology_type": "CLOUD"}
    both = {**saved, "status": "MAINTENANCE"}
    baseline = _read_inventory_pref(pw_page)
    failed: list = []

    def misdirect_me(route):
        failed.append(route.request)
        route.continue_(url=f"{HOST_BASE_URL}/api/auth/no-such-route-2274")

    try:
        pw_api(
            pw_page,
            "PATCH",
            "/user-profile/preferences",
            json={"saved_filters": {"inventory": saved}},
        )
        assert _read_inventory_pref(pw_page) == saved

        pw_page.route("**/api/auth/me", misdirect_me)
        with pw_page.expect_response(lambda r: r.url.endswith("/no-such-route-2274")):
            pw_page.goto(f"{HOST_BASE_URL}/inventory")
        expect(pw_page.get_by_placeholder("Search devices by name...")).to_have_value(
            saved["search"]
        )
        status_select = pw_page.get_by_label("Status", exact=True)
        with pw_page.expect_response(
            lambda r: pw_prefs_patch_carries(r, "inventory", both) and r.status == 200
        ):
            status_select.select_option("MAINTENANCE")
        assert _read_inventory_pref(pw_page) == both
        expect(pw_page.get_by_text("list settings")).to_have_count(0)
        # No answer of `/auth/me` ever reached the page: an admin has this menu.
        expect(pw_page.get_by_role("button", name="Administration")).to_have_count(0)
        assert failed
    finally:
        # The restore below must be the last preference write: refuse the page's own.
        pw_refuse_preference_writes(pw_page)
        _restore_inventory_pref(pw_page, baseline)
