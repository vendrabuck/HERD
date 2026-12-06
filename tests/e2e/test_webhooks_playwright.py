"""Playwright e2e test for the Webhooks page (issue #1330, INTEG-UI-6 to INTEG-UI-9).

Registers a webhook through `/admin/webhooks` against the integration service's
in-network echo sink, reads the one-time signing key off the dialog, proves through
the API that the subscription exists as registered and that no read carries the key,
proves the page kept the key nowhere a later visitor could read (local and session
storage, the URL, the page after the dialog closes), then pauses, resumes, opens the
deliveries view, and deletes, each through the UI and each proved through the API
(the delete also through the secrets list: the key is gone with the subscription,
INTEG-HOOK-25). No delivery is driven: the key's use in a signature is pinned by
`tests/integration/test_webhooks_flow.py` (`test_signing_key_lives_in_the_secrets_service`).
There is no key rotation to drive: the routes offer none (INTEG-HOOK-26).

While the register request is held, Escape is pressed twice: the dialog must stay
open and then show the key. Chrome closes a modal dialog natively on a repeated
Escape with no click between, with no `cancel` the page can refuse; the shared
`Modal` (through `useModalDialog`) takes Escape on keydown and shows the dialog
again while its owner holds the request. If this step fails, the key would be
issued out of sight.

The key is never put in an assertion's rendered values or in a Playwright
expectation: every check that holds it compares first and asserts a boolean with a
neutral message, so a failure cannot print a live key into the log.

Uses the pw_page fixture and pw_login; every UI mutation is anchored on its own HTTP
response before the API read-back (the #1169 rule): pause, resume, the deliveries
read, and delete through pw_click_for_response, the held register through
expect_response. The description carries a millisecond stamp, so every locator on a
control named with it is exact and matches this run's row only (the #1411 rule).

Shared-stack contract: the subscription lists only `device.health_transition`, so it
is sent no reservation event the rest of the suite causes, and it is deleted in the
`finally` if the test did not delete it (found by its description when the test
failed before it read the register answer). The delete removes its signing key and
its ledger, so a run leaves nothing behind.

NOT RUN by the agent that wrote it (no stack available in its worktree).
Requires the live gate (`make test-e2e`) to execute.
"""

import re
import time

import httpx
from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, pw_click_for_response, pw_login

# The integration service's in-network echo sink: the one webhook target the test
# stack admits (docker-compose.override.yml names `integration` in
# WEBHOOK_ALLOWED_HOSTS). The browser never requests it.
ECHO_TARGET = "http://integration:8000/webhooks/echo"
EVENT = "device.health_transition"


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


# The register POST alone; the list GET and every other webhook route pass by.
_REGISTER_ROUTE = re.compile(r".*/api/v1/webhooks$")


def _row_by_description(page, description: str) -> dict | None:
    rows = [w for w in _api(page, "GET", "/v1/webhooks").json() if w["description"] == description]
    assert len(rows) <= 1, f"more than one webhook described {description}"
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


def test_webhook_register_shows_key_once_then_pause_resume_deliveries_delete(pw_page):
    """Register through the UI, verify through the API, pause, resume, read deliveries, delete."""
    pw_login(pw_page)
    description = f"e2e-pw-webhook-{int(time.time() * 1000)}"
    webhook_id = None
    deleted = False

    try:
        pw_page.goto(f"{HOST_BASE_URL}/admin/webhooks")
        expect(pw_page.get_by_role("heading", name="Webhooks", exact=True)).to_be_visible()
        register_button = pw_page.get_by_role("button", name="Register Webhook", exact=True)
        register_button.click()

        dialog = pw_page.locator("dialog[open]")
        expect(dialog).to_have_accessible_name("Register webhook")
        dialog.locator("#webhook-url").fill(ECHO_TARGET)
        dialog.get_by_role("checkbox", name=EVENT, exact=True).check()
        dialog.locator("#webhook-description").fill(description)

        # Hold the register POST so the in-flight dialog can be tried with Escape.
        # Held routes are continued while the handler is still installed.
        held = []
        releasing = {"now": False}

        def _hold_register(route):
            if route.request.method == "POST" and not releasing["now"]:
                held.append(route)
            else:
                route.continue_()

        pw_page.route(_REGISTER_ROUTE, _hold_register)

        def _is_register(r):
            return r.request.method == "POST" and r.url.split("?")[0].endswith("/api/v1/webhooks")

        with pw_page.expect_response(_is_register) as register_response:
            dialog.get_by_role("button", name="Register", exact=True).click()
            expect(dialog.get_by_role("button", name="Registering...", exact=True)).to_be_disabled()
            for _ in range(100):  # up to five seconds for the handler to run
                if held:
                    break
                pw_page.wait_for_timeout(50)
            assert held, "the register POST was not held"
            # --- Escape twice while the request is out: the dialog stays ---
            pw_page.keyboard.press("Escape")
            pw_page.keyboard.press("Escape")
            expect(pw_page.locator("dialog[open]")).to_have_count(1)
            expect(dialog).to_have_accessible_name("Register webhook")
            releasing["now"] = True
            while held:
                held.pop().continue_()
        pw_page.unroute(_REGISTER_ROUTE)
        resp = register_response.value
        assert resp.status == 201, f"register answered {resp.status}"
        created = resp.json()
        webhook_id = created["id"]

        # --- The one-time display: the dialog shows exactly the answer's key ---
        expect(dialog).to_have_accessible_name("Webhook registered")
        field = dialog.get_by_role("textbox", name="Signing key", exact=True)
        signing_key = field.input_value()
        shows_answer = signing_key == created["secret"]
        assert shows_answer, "the dialog does not show the key the register answer carried"
        long_enough = len(signing_key) >= 32
        assert long_enough, "the shown key is shorter than 32 characters"
        expect(dialog.get_by_role("button", name="Copy signing key", exact=True)).to_be_focused()
        expect(dialog.get_by_text("You will not see it again", exact=False)).to_be_visible()
        # The target URL in the summary is text, never a link.
        expect(dialog.get_by_role("link")).to_have_count(0)

        # --- Effect: the subscription exists as registered, and no read carries the key ---
        row = _row_by_description(pw_page, description)
        assert row is not None
        assert row["id"] == webhook_id
        assert row["target_url"] == ECHO_TARGET
        assert row["event_types"] == [EVENT]
        assert row["is_active"] is True
        has_secret_field = "secret" in row
        assert not has_secret_field, "the list row carries a secret field"
        single = _api(pw_page, "GET", f"/v1/webhooks/{webhook_id}")
        in_single = signing_key in single.text
        assert not in_single, "the single read carries the key"
        in_list = signing_key in _api(pw_page, "GET", "/v1/webhooks").text
        assert not in_list, "the list carries the key"

        # --- Nowhere else in the browser ---
        in_url = signing_key in pw_page.url
        assert not in_url, "the key is in the page URL"
        in_storage = any(signing_key in (v or "") for v in pw_page.evaluate(_STORAGE_VALUES_JS))
        assert not in_storage, "the key is in local or session storage"

        # --- Done drops it, and focus returns to the control that opened it ---
        dialog.get_by_role("button", name="Done", exact=True).click()
        expect(pw_page.locator("dialog[open]")).to_have_count(0)
        expect(register_button).to_be_focused()
        in_page = signing_key in pw_page.content()
        assert not in_page, "the key is still in the page after Done"

        # --- The row in the table (its description cell, exactly) ---
        name_cell = pw_page.get_by_role("cell", name=description, exact=True)
        table_row = pw_page.locator("tr", has=name_cell)
        expect(table_row).to_have_count(1)
        expect(table_row.get_by_text("Active", exact=True)).to_be_visible()
        expect(table_row.get_by_role("link")).to_have_count(0)

        # --- Pause through the UI, behind the confirm ---
        table_row.get_by_role("button", name=f"Pause webhook {description}", exact=True).click()
        confirm = pw_page.locator("dialog[open]")
        expect(confirm).to_have_accessible_name("Pause webhook")
        pw_click_for_response(
            pw_page,
            confirm.get_by_role("button", name="Pause", exact=True),
            "PATCH",
            f"/api/v1/webhooks/{webhook_id}",
            status=200,
        )
        expect(table_row.get_by_text("Paused", exact=True)).to_be_visible()
        assert _api(pw_page, "GET", f"/v1/webhooks/{webhook_id}").json()["is_active"] is False

        # --- Resume through the UI, no confirm ---
        pw_click_for_response(
            pw_page,
            table_row.get_by_role("button", name=f"Resume webhook {description}", exact=True),
            "PATCH",
            f"/api/v1/webhooks/{webhook_id}",
            status=200,
        )
        expect(table_row.get_by_text("Active", exact=True)).to_be_visible()
        assert _api(pw_page, "GET", f"/v1/webhooks/{webhook_id}").json()["is_active"] is True

        # --- Deliveries: the view shows what the ledger route answers ---
        show = f"Show deliveries of webhook {description}"
        ledger_resp = pw_click_for_response(
            pw_page,
            table_row.get_by_role("button", name=show, exact=True),
            "GET",
            f"/api/v1/webhooks/{webhook_id}/deliveries",
            status=200,
        )
        shown_ledger = ledger_resp.json()
        deliveries = pw_page.locator("dialog[open]")
        expect(deliveries).to_have_accessible_name(f"Deliveries of {description}")
        expect(deliveries.get_by_role("link")).to_have_count(0)
        if shown_ledger:
            expect(deliveries.locator("tbody tr")).to_have_count(len(shown_ledger))
        else:
            expect(deliveries.get_by_text("No deliveries yet", exact=True)).to_be_visible()
        deliveries.get_by_role("button", name="Close dialog", exact=True).click()
        expect(pw_page.locator("dialog[open]")).to_have_count(0)

        # --- Delete through the UI, behind the confirm ---
        table_row.get_by_role("button", name=f"Delete webhook {description}", exact=True).click()
        confirm = pw_page.locator("dialog[open]")
        expect(confirm).to_have_accessible_name("Delete webhook")
        pw_click_for_response(
            pw_page,
            confirm.get_by_role("button", name="Delete", exact=True),
            "DELETE",
            f"/api/v1/webhooks/{webhook_id}",
            status=204,
        )
        deleted = True
        expect(table_row).to_have_count(0)

        # --- Effect: the subscription and its signing key are gone ---
        gone = _api(pw_page, "GET", f"/v1/webhooks/{webhook_id}", allow_errors=True)
        assert gone.status_code == 404, gone.text
        names = {s["name"] for s in _api(pw_page, "GET", "/secrets/secrets").json()}
        assert f"webhook-signing-key-{webhook_id}" not in names
    finally:
        if webhook_id is None:
            # Released but never read back: find the row by its unique description,
            # best effort, so the test's own failure is the one reported.
            try:
                leftover = _row_by_description(pw_page, description)
            except (httpx.HTTPError, AssertionError):
                leftover = None
            webhook_id = leftover["id"] if leftover else None
        if webhook_id and not deleted:
            # The delete removes its signing key too (INTEG-HOOK-25).
            _api(pw_page, "DELETE", f"/v1/webhooks/{webhook_id}", allow_errors=True)
