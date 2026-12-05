"""Playwright e2e test for the API Tokens page (issue #1330, IAM-APITOK-12 and
IAM-APITOK-13).

Creates an API token through `/admin/api-tokens`, reads the one-time token
off the dialog, proves through the auth API that it is the real token (the
list row exists and active; the exchange answers 200), proves the page kept it
nowhere a later visitor could read (local and session storage, the URL, the
page after the dialog closes), then revokes it through the UI and proves the
revoke through the API (the row inactive; the exchange answers 401).

Uses the pw_page fixture and pw_login; every UI mutation is anchored on its
own HTTP response through pw_click_for_response (the #1169 rule) before the
API read-back.

Shared-stack contract: the token is minted for the signed-in admin's own
account with the `user` role and a unique name, and is revoked in the
`finally` if the test did not revoke it. The auth service has no route that
deletes a token row, so each run leaves one revoked row behind; a revoked
token can never be exchanged again (IAM-APITOK-8).

NOT RUN by the agent that wrote it (no stack available in its worktree).
Requires the live gate (`make test-e2e`) to execute.
"""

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

        resp = pw_click_for_response(
            pw_page,
            dialog.get_by_role("button", name="Create", exact=True),
            "POST",
            "/api/auth/tokens",
            status=201,
        )
        created = resp.json()
        token_id = created["id"]

        # --- The one-time display: the dialog shows exactly the answer's token ---
        expect(dialog).to_have_accessible_name("API token created")
        field = dialog.get_by_role("textbox", name="API token", exact=True)
        raw_token = field.input_value()
        assert raw_token == created["token"]
        assert len(raw_token) >= 32
        expect(dialog.get_by_role("button", name="Copy API token", exact=True)).to_be_focused()
        expect(dialog.get_by_text("You will not see it again", exact=False)).to_be_visible()

        # --- Effect: the row exists and is active, with the chosen fields ---
        row = _row_by_name(pw_page, token_name)
        assert row is not None
        assert row["id"] == token_id
        assert row["is_active"] is True
        assert row["role"] == "user"
        assert row["principal_id"] == me["id"]
        assert "token" not in row

        # --- Effect: the shown value is the real token ---
        exchanged = _exchange(raw_token)
        assert exchanged.status_code == 200, exchanged.text
        assert exchanged.json()["access_token"]

        # --- Nowhere else in the browser ---
        assert raw_token not in pw_page.url
        assert not any(raw_token in (v or "") for v in pw_page.evaluate(_STORAGE_VALUES_JS))

        # --- Done drops it, and focus returns to the control that opened it ---
        dialog.get_by_role("button", name="Done", exact=True).click()
        expect(pw_page.locator("dialog[open]")).to_have_count(0)
        expect(create_button).to_be_focused()
        assert raw_token not in pw_page.content()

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
        assert refused.status_code == 401, refused.text
    finally:
        if token_id and not revoked:
            _api(pw_page, "DELETE", f"/auth/tokens/{token_id}", allow_errors=True)
