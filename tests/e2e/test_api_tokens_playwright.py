"""Playwright e2e test for the API Tokens page (issue #1330, IAM-APITOK-12 and
IAM-APITOK-13).

Creates an API token through `/admin/api-tokens`, reads the one-time token
off the dialog, proves through the auth API that it is the real token (the
list row exists and active; the exchange answers 200), proves the page kept it
nowhere a later visitor could read (local and session storage, the URL, the
page after the dialog closes), then revokes it through the UI and proves the
revoke through the API (the row inactive; the exchange answers 401).

While the create request is held, Escape is pressed twice: the dialog must stay
open and then show the token. Chrome may fire a second `cancel` that the page
cannot block; if this step fails, the shared `Modal` closes natively while its
owner still holds the request, so the token would be minted out of sight.

The raw token is never put in an assertion's rendered values or in a Playwright
expectation: every check that holds it compares first and asserts a boolean
with a neutral message, so a failure cannot print a live token into the log.

Uses the pw_page fixture and pw_login; every UI mutation is anchored on its
own HTTP response before the API read-back (the #1169 rule): the revoke
through pw_click_for_response, the held create through expect_response.

Shared-stack contract: the token is minted for the signed-in admin's own
account with the `user` role and a unique name, and is revoked in the
`finally` if the test did not revoke it (found by its name when the test
failed before it read the create answer). The auth service has no route that
deletes a token row, so each run leaves one revoked row behind; a revoked
token can never be exchanged again (IAM-APITOK-8).

NOT RUN by the agent that wrote it (no stack available in its worktree).
Requires the live gate (`make test-e2e`) to execute.
"""

import re
import time

import httpx
from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, pw_click_for_response, pw_login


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


def _exchange(raw_token: str) -> httpx.Response:
    """The machine login: POST /auth/tokens/exchange, unauthenticated."""
    with httpx.Client(verify=False, timeout=30.0) as client:
        return client.post(f"{HOST_BASE_URL}/api/auth/tokens/exchange", json={"token": raw_token})


# The create POST alone; the list GET, the exchange, and the revoke pass by.
_CREATE_ROUTE = re.compile(r".*/api/auth/tokens$")


def _row_by_name(page, name: str) -> dict | None:
    rows = [t for t in _api(page, "GET", "/auth/tokens").json() if t["name"] == name]
    assert len(rows) <= 1, f"more than one token named {name}"
    return rows[0] if rows else None


# Every string the page keeps in web storage, read in the page.
_STORAGE_VALUES_JS = """() => {
  const out = [];
  for (const store of [window.localStorage, window.sessionStorage]) {
    for (let i = 0; i < store.length; i++) {
      const key = store.key(i);
      out.push(key, store.getItem(key));
    }
  }
  return out;
}"""


def test_api_token_create_shows_secret_once_then_revoke(pw_page):
    """Create through the UI, verify through the API and the exchange, revoke, verify."""
    pw_login(pw_page)
    me = _api(pw_page, "GET", "/auth/me").json()
    token_name = f"e2e-pw-api-token-{int(time.time() * 1000)}"
    token_id = None
    revoked = False

    try:
        pw_page.goto(f"{HOST_BASE_URL}/admin/api-tokens")
        expect(pw_page.get_by_role("heading", name="API Tokens", exact=True)).to_be_visible()
        create_button = pw_page.get_by_role("button", name="Create Token", exact=True)
        create_button.click()

        dialog = pw_page.locator("dialog[open]")
        expect(dialog).to_have_accessible_name("Create API token")
        dialog.locator("#api-token-name").fill(token_name)
        dialog.locator("#api-token-principal").select_option(me["id"])
        dialog.locator("#api-token-role").select_option("user")

        # Hold the create POST so the in-flight dialog can be tried with Escape.
        # Held routes are continued while the handler is still installed.
        held = []
        releasing = {"now": False}

        def _hold_create(route):
            if route.request.method == "POST" and not releasing["now"]:
                held.append(route)
            else:
                route.continue_()

        pw_page.route(_CREATE_ROUTE, _hold_create)

        def _is_create(r):
            return r.request.method == "POST" and r.url.split("?")[0].endswith("/api/auth/tokens")

        with pw_page.expect_response(_is_create) as create_response:
            dialog.get_by_role("button", name="Create", exact=True).click()
            expect(dialog.get_by_role("button", name="Creating...", exact=True)).to_be_disabled()
            for _ in range(100):  # up to five seconds for the handler to run
                if held:
                    break
                pw_page.wait_for_timeout(50)
            assert held, "the create POST was not held"
            # --- Escape twice while the request is out: the dialog stays ---
            pw_page.keyboard.press("Escape")
            pw_page.keyboard.press("Escape")
            expect(pw_page.locator("dialog[open]")).to_have_count(1)
            expect(dialog).to_have_accessible_name("Create API token")
            releasing["now"] = True
            while held:
                held.pop().continue_()
        pw_page.unroute(_CREATE_ROUTE)
        resp = create_response.value
        assert resp.status == 201, f"create answered {resp.status}"
        created = resp.json()
        token_id = created["id"]

        # --- The one-time display: the dialog shows exactly the answer's token ---
        expect(dialog).to_have_accessible_name("API token created")
        field = dialog.get_by_role("textbox", name="API token", exact=True)
        raw_token = field.input_value()
        shows_answer = raw_token == created["token"]
        assert shows_answer, "the dialog does not show the token the create answer carried"
        long_enough = len(raw_token) >= 32
        assert long_enough, "the shown token is shorter than 32 characters"
        expect(dialog.get_by_role("button", name="Copy API token", exact=True)).to_be_focused()
        expect(dialog.get_by_text("You will not see it again", exact=False)).to_be_visible()

        # --- Effect: the row exists and is active, with the chosen fields ---
        row = _row_by_name(pw_page, token_name)
        assert row is not None
        assert row["id"] == token_id
        assert row["is_active"] is True
        assert row["role"] == "user"
        assert row["principal_id"] == me["id"]
        has_token_field = "token" in row
        assert not has_token_field, "the list row carries a token field"

        # --- Effect: the shown value is the real token ---
        exchanged = _exchange(raw_token)
        assert exchanged.status_code == 200, exchanged.text
        assert exchanged.json()["access_token"]

        # --- Nowhere else in the browser ---
        in_url = raw_token in pw_page.url
        assert not in_url, "the token is in the page URL"
        in_storage = any(raw_token in (v or "") for v in pw_page.evaluate(_STORAGE_VALUES_JS))
        assert not in_storage, "the token is in local or session storage"

        # --- Done drops it, and focus returns to the control that opened it ---
        dialog.get_by_role("button", name="Done", exact=True).click()
        expect(pw_page.locator("dialog[open]")).to_have_count(0)
        expect(create_button).to_be_focused()
        in_page = raw_token in pw_page.content()
        assert not in_page, "the token is still in the page after Done"

        # --- The row in the table (its name cell, exactly) ---
        table_row = pw_page.locator(
            "tr", has=pw_page.get_by_role("cell", name=token_name, exact=True)
        )
        expect(table_row).to_have_count(1)
        expect(table_row.get_by_text("Active", exact=True)).to_be_visible()

        # --- Revoke through the UI, behind the confirm ---
        table_row.get_by_role("button", name=f"Revoke API token {token_name}", exact=True).click()
        confirm = pw_page.locator("dialog[open]")
        expect(confirm).to_have_accessible_name("Revoke API token")
        pw_click_for_response(
            pw_page,
            confirm.get_by_role("button", name="Revoke", exact=True),
            "DELETE",
            f"/api/auth/tokens/{token_id}",
            status=204,
        )
        revoked = True
        expect(table_row.get_by_text("Revoked", exact=True)).to_be_visible()
        expect(table_row.get_by_role("button")).to_have_count(0)

        # --- Effect: inactive, and the exchange now refuses it ---
        row = _row_by_name(pw_page, token_name)
        assert row is not None
        assert row["is_active"] is False
        refused = _exchange(raw_token)
        # The status alone: a 200 here would carry a live access token.
        status = refused.status_code
        assert status == 401, f"the exchange after revoke answered {status}"
    finally:
        if token_id is None:
            # Released but never read back: find the row by its unique name,
            # best effort, so the test's own failure is the one reported.
            try:
                leftover = _row_by_name(pw_page, token_name)
            except (httpx.HTTPError, AssertionError):
                leftover = None
            token_id = leftover["id"] if leftover else None
        if token_id and not revoked:
            _api(pw_page, "DELETE", f"/auth/tokens/{token_id}", allow_errors=True)
