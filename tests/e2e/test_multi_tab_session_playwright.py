"""Playwright e2e for issue #1316: a refresh in one tab never signs out another.

Auth rotates the refresh token on every use and refuses a used one with no
grace window (IAM-SESSION-2), and every tab of a browser profile shares the
two localStorage keys. Before the fix each tab read the tokens once, at load:
tab B refreshed with the token tab A had already rotated, got a 401, and
cleared the tokens both tabs share.

Two pages in ONE browser context are two tabs of one profile: they share
localStorage, receive each other's `storage` events, and share Web Locks.
The access token lives 30 minutes, too long to wait for, so each page's next
API GET is answered once with a fabricated 401 through `page.route`; the
refresh that follows is real. Tab A refreshes first. In a real browser tab B
then adopts A's new pair through the `storage` event before it acts; B acts
WITHOUT a reload (a client-side navigation), so its fabricated 401 arrives
carrying A's new access token and B refreshes with A's new refresh token.
Before the fix B kept the pair it loaded with and refreshed the rotated-away
one. Every storage read waits for the page to have written the new pair
(`page.wait_for_function`), since a refresh response arrives before the page
stores its result. The test logs its session out at the end.

The effect is read back from the backend: the refresh token both tabs started
with is refused by auth afterwards (the rotation really happened), and each
tab's stored access token answers `GET /api/auth/me`. Nothing is mutated
beyond the admin's refresh-token rows, which auth owns and expires.

The second test (IAM-UI-2) holds one request of a tab, changes the signed-in
account, and checks that the page shows and stores the signed-in account's own
values. The held request is answered by the test and never reaches the backend.
"""

import json
import re
import uuid

import httpx
import pytest
from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, pw_api, pw_login

WAIT_MS = 15000

# The seeded non-admin account (`make seed`).
USER1 = {"email": "user1@herd.dev", "password": "user1user1xx"}
PROFILE_ROUTE = "**/api/auth/me/profile"

_PASS_THROUGH = ("/api/auth/refresh", "/api/auth/login", "/api/auth/logout")


def _answer_next_api_get_with_401(page) -> None:
    """Fabricate a 401 for this page's next API GET (auth's own routes excluded), once."""
    state = {"used": False}

    def handler(route):
        request = route.request
        if (
            not state["used"]
            and request.method == "GET"
            and not any(part in request.url for part in _PASS_THROUGH)
        ):
            state["used"] = True
            route.fulfill(
                status=401,
                content_type="application/json",
                body='{"detail": "Could not validate credentials"}',
            )
            return
        route.continue_()

    page.route("**/api/**", handler)


def _is_refresh_post(response) -> bool:
    return response.request.method == "POST" and response.url.split("?", 1)[0].endswith(
        "/api/auth/refresh"
    )


def _wait_for_new_refresh_token(page, previous: str) -> None:
    """Wait until this page's storage holds a refresh token other than `previous`."""
    page.wait_for_function(
        "r => localStorage.getItem('refresh_token') !== null"
        " && localStorage.getItem('refresh_token') !== r",
        arg=previous,
        timeout=WAIT_MS,
    )


def _stored_tokens(page) -> tuple[str | None, str | None]:
    return tuple(
        page.evaluate(
            "() => [localStorage.getItem('access_token'), localStorage.getItem('refresh_token')]"
        )
    )


def test_refresh_in_one_tab_keeps_the_other_tab_signed_in(pw_contexts):
    context = pw_contexts.new(ignore_https_errors=True)
    page_a = context.new_page()
    pw_login(page_a)
    page_b = context.new_page()
    page_b.goto(f"{HOST_BASE_URL}/inventory")
    expect(page_b).to_have_url(re.compile(r"/inventory"), timeout=WAIT_MS)
    _access_1, refresh_1 = _stored_tokens(page_b)
    assert refresh_1, "page B should share page A's stored session"

    # Tab A: its next API GET is refused, so it refreshes the shared token.
    _answer_next_api_get_with_401(page_a)
    with page_a.expect_response(_is_refresh_post, timeout=WAIT_MS) as refresh_a:
        page_a.reload()
    assert refresh_a.value.status == 200, refresh_a.value.text()
    expect(page_a).not_to_have_url(re.compile(r"/login"))
    _wait_for_new_refresh_token(page_a, refresh_1)
    _access_2, refresh_2 = _stored_tokens(page_a)
    assert refresh_2 and refresh_2 != refresh_1

    # The rotation is real: auth now refuses the token both tabs started with.
    with httpx.Client(verify=False, timeout=30.0) as client:
        stale = client.post(f"{HOST_BASE_URL}/api/auth/refresh", json={"refresh_token": refresh_1})
    assert stale.status_code == 401, stale.text

    # Tab B acts without a reload, and its next API GET is refused too.
    _answer_next_api_get_with_401(page_b)
    with page_b.expect_response(_is_refresh_post, timeout=WAIT_MS) as refresh_b:
        page_b.get_by_role("link", name="Topology", exact=True).click()
    assert refresh_b.value.status == 200, refresh_b.value.text()
    expect(page_b).to_have_url(re.compile(r"/topology"), timeout=WAIT_MS)
    expect(page_b).not_to_have_url(re.compile(r"/login"))

    # B refreshed with the token A rotated to, never the stale one.
    sent = refresh_b.value.request.post_data_json
    assert sent == {"refresh_token": refresh_2}, sent

    # Both tabs hold one live session, read back from the backend.
    _wait_for_new_refresh_token(page_b, refresh_2)
    access_3, refresh_3 = _stored_tokens(page_b)
    assert refresh_3 and refresh_3 not in (refresh_1, refresh_2)
    assert _stored_tokens(page_a) == (access_3, refresh_3)
    assert pw_api(page_b, "GET", "/auth/me").status_code == 200
    page_a.reload()
    expect(page_a).not_to_have_url(re.compile(r"/login"), timeout=WAIT_MS)
    assert pw_api(page_a, "GET", "/auth/me").status_code == 200
    # The access tokens are not compared: two tokens minted for one account in
    # the same second carry the same claims and are byte-identical, so only the
    # refresh tokens, which are random, prove the two rotations.

    # Log the test's session out: revoke the live refresh token.
    _, live_refresh = _stored_tokens(page_a)
    with httpx.Client(verify=False, timeout=30.0) as client:
        client.post(f"{HOST_BASE_URL}/api/auth/logout", json={"refresh_token": live_refresh})


@pytest.mark.parametrize("status", [200, 401], ids=["saved", "refused with 401"])
def test_a_save_belongs_to_the_account_it_was_sent_for(pw_contexts, status):
    context = pw_contexts.new(ignore_https_errors=True)
    page_a = context.new_page()
    pw_login(page_a)
    admin = pw_api(page_a, "GET", "/auth/me").json()

    # Tab A sends a profile save as the admin; the test holds its answer.
    held = []
    page_a.route(PROFILE_ROUTE, held.append)
    page_a.goto(f"{HOST_BASE_URL}/settings")
    name_a = page_a.get_by_label("Name", exact=True)
    expect(name_a).to_have_value(admin["full_name"], timeout=WAIT_MS)
    new_name = f"E2E held {uuid.uuid4().hex[:8]}"
    name_a.fill(new_name)
    page_a.get_by_role("button", name="Save profile", exact=True).click()
    for _ in range(WAIT_MS // 100):
        if held:
            break
        page_a.wait_for_timeout(100)
    assert len(held) == 1, "the profile save was not sent"

    # Tab B signs the browser out and in again as another account; tab A follows.
    page_b = context.new_page()
    page_b.goto(f"{HOST_BASE_URL}/topology")
    page_b.get_by_role("button", name="Logout", exact=True).click()
    expect(page_a).to_have_url(re.compile(r"/login"), timeout=WAIT_MS)
    page_b.locator("#login-email").fill(USER1["email"])
    page_b.locator("#login-password").fill(USER1["password"])
    with page_b.expect_response(
        lambda r: r.request.method == "POST" and r.url.endswith("/api/auth/login")
    ) as login:
        page_b.get_by_role("button", name="Sign in", exact=True).click()
    if login.value.status == 401:
        pytest.skip("seeded user1 cannot log in: run `make seed`")
    assert login.value.status == 200, login.value.status
    expect(page_a).to_have_url(re.compile(r"/topology"), timeout=WAIT_MS)
    user = pw_api(page_a, "GET", "/auth/me").json()
    assert user["id"] != admin["id"]
    header_a = page_a.locator("header")
    expect(header_a.get_by_text(user["full_name"], exact=True)).to_be_visible(timeout=WAIT_MS)

    # Now the held save is answered.
    body = {**admin, "full_name": new_name} if status == 200 else {"detail": "expired"}
    with page_a.expect_response(
        lambda r: r.url.split("?", 1)[0].endswith("/api/auth/me/profile"), timeout=WAIT_MS
    ):
        held[0].fulfill(status=status, content_type="application/json", body=json.dumps(body))

    # The page reads and shows the signed-in account, and sent nothing more for the save.
    header_a.get_by_role("link", name="Settings", exact=True).click()
    expect(page_a.get_by_label("Name", exact=True)).to_have_value(
        user["full_name"], timeout=WAIT_MS
    )
    expect(header_a.get_by_text(user["full_name"], exact=True)).to_be_visible()
    expect(page_a.get_by_text(new_name)).to_have_count(0)
    expect(page_a.get_by_text("Profile saved", exact=True)).to_have_count(0)
    expect(page_a.get_by_text("Failed to save profile", exact=True)).to_have_count(0)
    assert len(held) == 1, "the save was sent again"
    assert pw_api(page_a, "GET", "/auth/me").json()["full_name"] == user["full_name"]

    # Sign the test's session out.
    _, live_refresh = _stored_tokens(page_a)
    with httpx.Client(verify=False, timeout=30.0) as client:
        client.post(f"{HOST_BASE_URL}/api/auth/logout", json={"refresh_token": live_refresh})
