"""Playwright e2e test for user group CRUD with effect assertions (issue #388 item 2).

Creates a user group through the UI, adds a member via the TransferList, then
verifies both the group and its membership through the auth service API
(never the UI's own toast/render as the assertion). Deletes the group through
the admin group list's Delete action (GroupDetailPage has no delete surface;
GroupsPage does, per frontend/src/pages/admin/GroupsPage.tsx) and confirms it
is gone via the API.

A second test pins that a move leaves out a ticked user the search hides (issue #2269).

Uses the pw_page fixture (plain playwright sync API; see conftest.py's
pw_browser docstring for why this is not the pytest-playwright plugin) and
the shared pw_login helper for the main-app login form.
"""

import re
import time

import httpx
import pytest
from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, log_cleanup_failure, pw_api, pw_click_for_response, pw_login


def _token(page) -> str | None:
    return page.evaluate("() => window.localStorage.getItem('access_token')")


def _api(page, method, path, **kwargs):
    """Authenticated host-side HERD API request, using the browser's own JWT."""
    allow_errors = kwargs.pop("allow_errors", False)
    token = _token(page)
    headers = kwargs.pop("headers", {}) or {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    url = f"{HOST_BASE_URL}/api{path}"
    with httpx.Client(verify=False, timeout=30.0) as client:
        resp = client.request(method, url, headers=headers, **kwargs)
    if not allow_errors:
        resp.raise_for_status()
    return resp


def _pick_member_candidate(page):
    """Pick an existing user (not the logged-in admin) to add as a group member.

    Reads the same /auth/users listing the TransferList's "Available Users"
    pane draws from, so the candidate is guaranteed to be selectable there.
    Must be called after login: it needs the browser's JWT to call the API.
    """
    me = _api(page, "GET", "/auth/me").json()
    users = _api(page, "GET", "/auth/users", params={"skip": 0, "limit": 500}).json()["items"]
    for u in users:
        if u["id"] != me["id"]:
            return u
    pytest.skip("no other user exists to add as a group member")


def test_group_create_membership_and_delete(pw_page):
    """Full UI create -> add member -> API verify -> UI delete -> API verify-gone cycle."""
    pw_login(pw_page)
    member = _pick_member_candidate(pw_page)
    group_name = f"e2e-pw-group-{int(time.time() * 1000)}"
    group_desc = "Playwright e2e test group (issue #388 item 2)"
    group_id = None

    try:
        # --- Create the group through the UI ---
        pw_page.goto(f"{HOST_BASE_URL}/admin/groups")
        pw_page.get_by_role("button", name="Create User Group").click()
        pw_page.wait_for_url("**/admin/groups/new")

        pw_page.fill("#group-name", group_name)
        pw_page.fill("#group-desc", group_desc)
        pw_page.get_by_role("button", name="Create", exact=True).click()

        # Successful create redirects to /admin/groups/{id}.
        pw_page.wait_for_url(re.compile(r".*/admin/groups/[0-9a-f-]{36}$"))
        group_id = pw_page.url.rstrip("/").rsplit("/", 1)[-1]

        # --- Add a member via the TransferList ---
        expect(pw_page.get_by_text("Members (0)")).to_be_visible()
        available_search = pw_page.locator("input[placeholder='Search...']").nth(0)
        available_search.fill(member["email"])
        expect(pw_page.get_by_text(member["username"], exact=True)).to_be_visible()

        # Exactly one row is left in the Available pane after the filter; its
        # checkbox is the only checkbox on the page (Members starts empty).
        pw_page.locator("input[type='checkbox']").first.click()
        pw_page.get_by_title(re.compile("to members")).click()
        expect(pw_page.get_by_text("Members (1)")).to_be_visible()

        # --- Effect assertion: verify via the auth API, not the UI toast ---
        detail = _api(pw_page, "GET", f"/auth/groups/{group_id}").json()
        assert detail["name"] == group_name
        assert detail["description"] == group_desc
        member_ids = {m["user_id"] for m in detail["members"]}
        assert member["id"] in member_ids

        # --- Delete via the UI (the group list page's Delete action) ---
        pw_page.goto(f"{HOST_BASE_URL}/admin/groups")
        row = pw_page.locator("tr", has_text=group_name)
        expect(row).to_be_visible()
        row.get_by_role("button", name="Delete", exact=True).click()

        dialog = pw_page.locator("dialog[open]")
        expect(dialog).to_be_visible()
        dialog.get_by_role("button", name="Delete", exact=True).click()
        expect(pw_page.locator("tr", has_text=group_name)).to_have_count(0)

        # --- Effect assertion: gone via the API ---
        gone = _api(pw_page, "GET", f"/auth/groups/{group_id}", allow_errors=True)
        assert gone.status_code == 404
        group_id = None
    finally:
        if group_id:
            _api(pw_page, "DELETE", f"/auth/groups/{group_id}", allow_errors=True)


def _two_users_a_search_tells_apart(page):
    """Two accounts, neither listed when the transfer list is searched for the other's email."""
    users = pw_api(page, "GET", "/auth/users", params={"skip": 0, "limit": 500}).json()["items"]

    def listed(user, search):
        # The transfer list's own match: name or email, ignoring case.
        return any(search.lower() in user[key].lower() for key in ("username", "email"))

    for one in users:
        for two in users:
            if not listed(one, two["email"]) and not listed(two, one["email"]):
                return one, two
    pytest.skip("no two users whose emails a search tells apart")


def test_a_move_leaves_out_a_ticked_user_the_search_hides(pw_page):
    """Issue #2269: a move takes only the users listed and ticked, and the button counts them.

    Ticks one user, searches for another, and moves that one in: the group then has
    exactly the second user, read back through the API. The same the other way: with both
    users in the group, a removal under a search leaves the hidden user a member.
    """
    pw_login(pw_page)
    hidden, shown = _two_users_a_search_tells_apart(pw_page)
    # An add takes a user out of "Not Grouped"; whoever was in it is put back at the end.
    default_group = next(
        (
            g["id"]
            for g in pw_api(pw_page, "GET", "/auth/groups", params={"limit": 500}).json()["items"]
            if g["name"] == "Not Grouped"
        ),
        None,
    )
    in_default = []
    if default_group:
        detail = pw_api(pw_page, "GET", f"/auth/groups/{default_group}").json()
        in_default = [
            m["user_id"] for m in detail["members"] if m["user_id"] in (hidden["id"], shown["id"])
        ]
    group_name = f"e2e-pw-hidden-tick-{int(time.time() * 1000)}"
    group_id = pw_api(pw_page, "POST", "/auth/groups", json={"name": group_name}).json()["id"]

    def members():
        detail = pw_api(pw_page, "GET", f"/auth/groups/{group_id}").json()
        return {m["user_id"] for m in detail["members"]}

    def row(user):
        # By the exact email, so no other account's row can match.
        return pw_page.locator("label").filter(has=pw_page.get_by_text(user["email"], exact=True))

    def tick_then_search_then_move(search_index, to, url_end):
        search = pw_page.get_by_placeholder("Search...").nth(search_index)
        move = pw_page.get_by_title(re.compile(rf"^Move \d+ to {to}$"))

        search.fill(hidden["email"])
        row(hidden).get_by_role("checkbox").check()
        expect(move).to_contain_text("Move 1")

        search.fill(shown["email"])
        expect(row(shown)).to_be_visible()
        expect(row(hidden)).to_have_count(0)
        expect(move).to_be_disabled()

        row(shown).get_by_role("checkbox").check()
        expect(move).to_contain_text("Move 1")
        pw_click_for_response(pw_page, move, "POST", url_end)

    try:
        pw_page.goto(f"{HOST_BASE_URL}/admin/groups/{group_id}")
        expect(pw_page.get_by_text("Members (0)")).to_be_visible()

        tick_then_search_then_move(0, "members", f"/auth/groups/{group_id}/members/bulk")
        assert members() == {shown["id"]}
        expect(pw_page.get_by_text("Members (1)")).to_be_visible()

        # The hidden tick did not wait for the search to be cleared.
        pw_page.get_by_placeholder("Search...").nth(0).fill(hidden["email"])
        expect(row(hidden).get_by_role("checkbox")).not_to_be_checked()

        pw_api(
            pw_page,
            "POST",
            f"/auth/groups/{group_id}/members/bulk",
            json={"user_ids": [hidden["id"]]},
        )
        pw_page.reload()
        expect(pw_page.get_by_text("Members (2)")).to_be_visible()

        tick_then_search_then_move(
            1, "available users", f"/auth/groups/{group_id}/members/bulk-remove"
        )
        assert members() == {hidden["id"]}
    finally:
        # Each cleanup runs also when the other raises (a timeout).
        try:
            if in_default:
                resp = pw_api(
                    pw_page,
                    "POST",
                    f"/auth/groups/{default_group}/members/bulk",
                    json={"user_ids": in_default},
                    allow_errors=True,
                )
                log_cleanup_failure("Not Grouped membership", str(in_default), resp)
        finally:
            resp = pw_api(pw_page, "DELETE", f"/auth/groups/{group_id}", allow_errors=True)
            log_cleanup_failure("user group", group_id, resp)
