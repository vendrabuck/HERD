"""Playwright e2e tests: a write whose answer is lost is never called failed (#2489, #2487, #2467).

In a real browser, against real services:

- an add to a user group is stored and its connection then cut: the page says that the
  members may have been added, and lists the one that was;
- a save of the profile is never answered: the page says within 15 seconds that it may
  have been saved, and a second save is stored;
- a list page's read of the saved list settings waits on a token refresh whose lock another
  tab holds: the notice comes within 15 seconds, and Retry reads the settings.

The batch of connections whose answer is lost is in `test_connections_bulk_playwright.py`,
beside the devices it needs (#2574).
"""

import re
import time
import uuid

from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, pw_api, pw_login

# The page gives a settings request 15 seconds; the wait here ends before the 20 seconds a
# tab waits for the refresh lock, so a limit that leaves that wait out fails.
LIMIT_MS = 15_000
WITHIN_LIMIT_MS = LIMIT_MS + 3_500
WAIT_MS = 15_000


def test_an_add_whose_answer_is_cut_says_the_member_may_have_been_added(pw_page):
    page = pw_page
    pw_login(page)
    me = pw_api(page, "GET", "/auth/me").json()
    name = f"e2e-pw-lost-add-{int(time.time() * 1000)}"
    group_id = pw_api(page, "POST", "/auth/groups", json={"name": name}).json()["id"]
    # An add takes a user out of "Not Grouped"; it is put back at the end.
    groups = pw_api(page, "GET", "/auth/groups", params={"limit": 500}).json()["items"]
    default = next((g["id"] for g in groups if g["name"] == "Not Grouped"), None)
    was_ungrouped = default is not None and me["id"] in {
        m["user_id"] for m in pw_api(page, "GET", f"/auth/groups/{default}").json()["members"]
    }

    def store_then_cut(route) -> None:
        assert route.fetch().ok
        route.abort("connectionreset")

    try:
        page.goto(f"{HOST_BASE_URL}/admin/groups/{group_id}")
        expect(page.get_by_text("Members (0)")).to_be_visible(timeout=WAIT_MS)
        page.get_by_placeholder("Search...").first.fill(me["email"])
        row = page.locator("label").filter(has=page.get_by_text(me["email"], exact=True))
        row.get_by_role("checkbox").check()
        page.route(f"**/api/auth/groups/{group_id}/members/bulk", store_then_cut)
        page.get_by_title(re.compile(r"^Move \d+ to members$")).click()

        said = page.get_by_text("No usable answer came back, so the members may have been added.")
        expect(said).to_be_visible(timeout=WAIT_MS)
        expect(page.get_by_text("Members (1)")).to_be_visible(timeout=WAIT_MS)
        expect(page.get_by_text("Failed to add members")).to_have_count(0)
        # It asks for a look at the list, so it stays longer than a toast does.
        page.wait_for_timeout(6_000)
        expect(said).to_be_visible()
    finally:
        pw_api(page, "DELETE", f"/auth/groups/{group_id}", allow_errors=True)
        if was_ungrouped:
            pw_api(
                page,
                "POST",
                f"/auth/groups/{default}/members/bulk",
                json={"user_ids": [me["id"]]},
                allow_errors=True,
            )


def test_a_profile_save_that_is_never_answered_ends_and_can_be_repeated(pw_page):
    page = pw_page
    pw_login(page)
    baseline = pw_api(page, "GET", "/auth/me").json()["full_name"]
    wanted = f"Lost {uuid.uuid4().hex[:8]}"
    held = []
    url = "**/api/auth/me/profile"
    try:
        page.goto(f"{HOST_BASE_URL}/settings")
        field = page.locator("#settings-profile-full-name")
        expect(field).to_have_value(baseline, timeout=WAIT_MS)
        page.route(url, held.append)
        field.fill(wanted)
        page.get_by_role("button", name="Save profile", exact=True).click()
        saving = page.get_by_role("button", name="Saving...", exact=True)
        expect(saving).to_be_disabled()

        said = page.get_by_text("No usable answer came back, so the profile may have been saved.")
        expect(said).to_be_visible(timeout=WITHIN_LIMIT_MS)
        assert len(held) == 1
        save = page.get_by_role("button", name="Save profile", exact=True)
        expect(save).to_be_enabled()
        expect(field).to_have_value(wanted)

        page.unroute(url)
        with page.expect_response(lambda r: r.url.endswith("/api/auth/me/profile")) as saved:
            save.click()
        assert saved.value.ok
        assert pw_api(page, "GET", "/auth/me").json()["full_name"] == wanted
    finally:
        pw_api(page, "PATCH", "/auth/me/profile", json={"full_name": baseline}, allow_errors=True)


def test_the_list_settings_notice_does_not_wait_for_another_tabs_refresh(pw_page):
    page = pw_page
    pw_login(page)
    other = page.context.new_page()
    try:
        # Another tab of the same browser holds the refresh lock and does not let go.
        other.goto(f"{HOST_BASE_URL}/settings")
        other.evaluate(
            "() => new Promise((granted) => {"
            " void navigator.locks.request('herd-auth-refresh', () => {"
            "  granted(); return new Promise(() => {}); }); })"
        )
        # The stored access token no longer passes, so every request of the page asks for a
        # refresh: the same account, with another signature.
        page.evaluate(
            "() => { const token = localStorage.getItem('access_token');"
            " const [head, body, sign] = token.split('.');"
            " const other = sign[5] === 'A' ? 'B' : 'A';"
            " localStorage.setItem('access_token',"
            "  [head, body, sign.slice(0, 5) + other + sign.slice(6)].join('.')); }"
        )
        page.goto(f"{HOST_BASE_URL}/inventory", wait_until="commit")
        notice = page.get_by_text("Could not load your saved list settings.")
        expect(notice).to_be_visible(timeout=WITHIN_LIMIT_MS)

        other.close()
        page.get_by_role("button", name="Retry loading your saved list settings").click()
        expect(notice).to_have_count(0, timeout=WAIT_MS)
        assert pw_api(page, "GET", "/user-profile/preferences").status_code == 200
    finally:
        if not other.is_closed():
            other.close()
