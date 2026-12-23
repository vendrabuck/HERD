"""Playwright e2e: an admin page says words, never an id, while a list it names from loads.

Issue #2152 (IAM-APITOK-12): the API Tokens page names each token's principal from the
account list. The browser holds that list's request, so the row must read `Loading name`
with no part of the principal's id; once it is let through, the row reads the username.
The held request is the page's own, sent on to the stack unchanged, so nothing is mocked.

The token this test creates belongs to the signed-in admin and is revoked in a finally.
"""

import threading
import time

import httpx
from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, pw_login


def _api(page, method, path, **kwargs):
    token = page.evaluate("() => window.localStorage.getItem('access_token')")
    with httpx.Client(verify=False, timeout=30.0) as client:
        resp = client.request(
            method,
            f"{HOST_BASE_URL}/api{path}",
            headers={"Authorization": f"Bearer {token}"},
            **kwargs,
        )
    return resp


def test_a_tokens_principal_reads_loading_name_until_the_accounts_arrive(pw_page):
    pw_login(pw_page)
    me = _api(pw_page, "GET", "/auth/me").json()
    name = f"e2e-names-{int(time.time() * 1000)}"
    created = _api(
        pw_page,
        "POST",
        "/auth/tokens",
        json={"name": name, "principal_id": me["id"], "role": "user"},
    )
    assert created.status_code == 201, created.text
    token_id = created.json()["id"]
    held: list = []
    released = threading.Event()

    def hold(route):
        if released.is_set():
            route.continue_()
        else:
            held.append(route)

    try:
        pw_page.route("**/api/auth/users?*", hold)
        pw_page.goto(f"{HOST_BASE_URL}/admin/api-tokens")
        cell = pw_page.locator("tr", has_text=name).locator("td").nth(1)
        expect(cell).to_have_text("Loading name")
        expect(cell).not_to_contain_text(me["id"][:8])
        assert held, "the page never asked for the accounts"
        released.set()
        for route in held:
            route.continue_()
        expect(cell).to_have_text(me["username"])
    finally:
        pw_page.unroute("**/api/auth/users?*")
        _api(pw_page, "DELETE", f"/auth/tokens/{token_id}")
