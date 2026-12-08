"""Playwright e2e test for the Secrets page (issue #1330, OPS-SECRET-25 to OPS-SECRET-28).

Creates a secret through `/admin/secrets` with two entries (a one-line value with
trailing spaces and a multi-line key), proves through the API that it exists as typed
and that its value arrived byte for byte (the host-side reveal, a route the page never
calls), and proves the value is nowhere the page can show or keep: the page's markup
after the dialog closes, the URL, local and session storage, and the body of every
response the page received from the secrets service. Then it replaces the value
through the Edit dialog and reads the new one back the same way; points a hypervisor
at the secret through the API and tries Delete in the UI, which the service refuses
(OPS-SECRET-13), so the page names the hypervisor and keeps the row; removes the
hypervisor; and deletes the secret through the UI, proved through the API (404).

A second test,
`test_secret_and_hypervisor_names_with_a_stray_isolate_close_reorder_nothing_outside`,
gives a secret and a hypervisor names holding U+2069 then U+202E, points the hypervisor
at the secret through the API, and checks from the laid-out word boxes that the delete
confirmation's and the in-use refusal toast's fixed words read left to right.

A value is never put in an assertion's rendered values or in a Playwright
expectation: every check that holds one compares first and asserts a boolean with a
neutral message, so a failure cannot print the value into the log.

Uses the pw_page fixture and pw_login; every UI mutation is anchored on its own HTTP
response before the API read-back (the #1169 rule) through pw_click_for_response.
The secret's name carries a millisecond stamp, so every locator on a control named
with it is exact and matches this run's row only (the #1411 rule); the toast lookup
is scoped to the toaster.

Shared-stack contract (the teardown order of docs/specs/TESTING.md): the hypervisor
is removed before the secret it references, and the `finally` removes whatever the
test made and did not remove itself, the hypervisor first, the secret found by its
unique name when the create answer was never read.

Neither test has been run: the agent that wrote them had no stack in its worktree.
Both require the live gate (`make test-e2e`) to execute.
"""

import time
import uuid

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


def _row_by_name(page, name: str) -> dict | None:
    rows = [s for s in _api(page, "GET", "/secrets/secrets").json() if s["name"] == name]
    assert len(rows) <= 1, f"more than one secret named {name}"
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


def _held_nowhere(page, responses, value: str, label: str) -> None:
    """The value is in no response the page got from the secrets service, not in
    the markup, the URL, or web storage. Asserts booleans only."""
    bodies = []
    for response in responses:
        try:
            bodies.append(response.text())
        except Exception:  # a 204, or a body the browser dropped: nothing to read
            bodies.append("")
    in_responses = any(value in body for body in bodies)
    assert not in_responses, f"a secrets response the page received carries the {label}"
    in_page = value in page.content()
    assert not in_page, f"the page's markup carries the {label}"
    in_url = value in page.url
    assert not in_url, f"the URL carries the {label}"
    in_storage = any(value in (v or "") for v in page.evaluate(_STORAGE_VALUES_JS))
    assert not in_storage, f"web storage carries the {label}"


def test_secret_create_replace_refused_delete_then_delete(pw_page):
    """Create through the UI, verify through the API, replace, a refused delete, delete."""
    pw_login(pw_page)
    stamp = int(time.time() * 1000)
    name = f"e2e-pw-secret-{stamp}"
    description = f"e2e secret {stamp}"
    first_value = f"e2e-value-{uuid.uuid4().hex}  "
    key_value = f"-----BEGIN KEY-----\nAAAA{uuid.uuid4().hex}\nBBBB\n-----END KEY-----\n"
    second_value = f"e2e-replaced-{uuid.uuid4().hex}"
    secret_id = None
    hypervisor_id = None
    deleted = False

    responses = []
    pw_page.on("response", lambda r: responses.append(r) if "/api/secrets/" in r.url else None)

    try:
        pw_page.goto(f"{HOST_BASE_URL}/admin/secrets")
        expect(pw_page.get_by_role("heading", name="Secrets", exact=True)).to_be_visible()
        create_button = pw_page.get_by_role("button", name="Create Secret", exact=True)
        create_button.click()

        dialog = pw_page.locator("dialog[open]")
        expect(dialog).to_have_accessible_name("Create secret")
        dialog.locator("#secret-name").fill(name)
        dialog.locator("#secret-type").select_option("password")
        dialog.locator("#secret-description").fill(description)
        dialog.get_by_label("Entry 1 key", exact=True).fill("password")
        first_field = dialog.get_by_label("Entry 1 value", exact=True)
        expect(first_field).to_have_attribute("type", "password")
        first_field.fill(first_value)
        dialog.get_by_role("button", name="Add entry", exact=True).click()
        dialog.get_by_label("Entry 2 key", exact=True).fill("private_key")
        dialog.get_by_role("checkbox", name="Entry 2 multi-line value", exact=True).check()
        dialog.get_by_label("Entry 2 value", exact=True).fill(key_value)

        created = pw_click_for_response(
            pw_page,
            dialog.get_by_role("button", name="Create", exact=True),
            "POST",
            "/api/secrets/secrets",
            status=201,
        ).json()
        secret_id = created["id"]
        expect(pw_page.locator("dialog[open]")).to_have_count(0)
        expect(create_button).to_be_focused()

        # --- Effect: the secret exists as typed, and its value arrived byte for byte ---
        row = _row_by_name(pw_page, name)
        assert row is not None
        assert row["id"] == secret_id
        assert row["type"] == "password"
        assert row["description"] == description
        assert row["managed_by"] is None
        stored = _api(pw_page, "GET", f"/secrets/secrets/{secret_id}/value").json()["data"]
        exact = stored == {"password": first_value, "private_key": key_value}
        assert exact, "the stored value differs from what was typed"

        # --- Nowhere else: the page never read it back ---
        name_cell = pw_page.get_by_role("cell", name=name, exact=True)
        table_row = pw_page.locator("tr", has=name_cell)
        expect(table_row).to_have_count(1)
        for value, label in ((first_value.strip(), "first value"), (key_value.strip(), "key")):
            _held_nowhere(pw_page, responses, value, label)
        reveal_calls = [r.url for r in responses if r.url.split("?")[0].endswith("/value")]
        assert reveal_calls == [], "the page called the reveal route"

        # --- Replace the value through the Edit dialog ---
        table_row.get_by_role("button", name=f"Edit secret {name}", exact=True).click()
        edit = pw_page.locator("dialog[open]")
        expect(edit).to_have_accessible_name(f'Edit secret "{name}"')
        edit.get_by_role("checkbox", name="Replace the stored value", exact=True).check()
        edit.get_by_label("Entry 1 key", exact=True).fill("password")
        edit.get_by_label("Entry 1 value", exact=True).fill(second_value)
        pw_click_for_response(
            pw_page,
            edit.get_by_role("button", name="Save", exact=True),
            "PUT",
            f"/api/secrets/secrets/{secret_id}",
            status=200,
        )
        expect(pw_page.locator("dialog[open]")).to_have_count(0)
        stored = _api(pw_page, "GET", f"/secrets/secrets/{secret_id}/value").json()["data"]
        replaced = stored == {"password": second_value}
        assert replaced, "the stored value is not the replacement"
        _held_nowhere(pw_page, responses, second_value, "replacement value")

        # --- A delete refused while a hypervisor references the secret ---
        hypervisor_name = f"e2e-pw-secret-hv-{stamp}"
        hypervisor_id = _api(
            pw_page,
            "POST",
            "/inventory/hypervisors",
            json={
                "name": hypervisor_name,
                "description": "e2e secrets page reference",
                "endpoint": "https://mock-hv.example:8006",
                "hypervisor_type": "mock",
                "secret_id": secret_id,
            },
        ).json()["id"]
        table_row.get_by_role("button", name=f"Delete secret {name}", exact=True).click()
        confirm = pw_page.locator("dialog[open]")
        expect(confirm).to_have_accessible_name("Delete secret")
        refused = pw_click_for_response(
            pw_page,
            confirm.get_by_role("button", name="Delete", exact=True),
            "DELETE",
            f"/api/secrets/secrets/{secret_id}",
            status=409,
        ).json()
        assert refused["detail"]["error"] == "secret_in_use"
        assert refused["detail"]["hypervisor_names"] == [hypervisor_name]
        toaster = pw_page.locator("[data-rht-toaster] [role='status']")
        toast = toaster.filter(has_text=hypervisor_name)
        expect(toast).to_be_visible()
        expect(table_row).to_have_count(1)
        assert _row_by_name(pw_page, name) is not None
        toast.get_by_role("button", name="Dismiss", exact=True).click()

        # The teardown order: the hypervisor goes before the secret it references.
        _api(pw_page, "DELETE", f"/inventory/hypervisors/{hypervisor_id}")
        hypervisor_id = None

        # --- Delete through the UI, behind the confirm ---
        table_row.get_by_role("button", name=f"Delete secret {name}", exact=True).click()
        confirm = pw_page.locator("dialog[open]")
        expect(confirm).to_have_accessible_name("Delete secret")
        pw_click_for_response(
            pw_page,
            confirm.get_by_role("button", name="Delete", exact=True),
            "DELETE",
            f"/api/secrets/secrets/{secret_id}",
            status=204,
        )
        deleted = True
        expect(table_row).to_have_count(0)
        gone = _api(pw_page, "GET", f"/secrets/secrets/{secret_id}", allow_errors=True)
        assert gone.status_code == 404, gone.text
    finally:
        if hypervisor_id:
            _api(pw_page, "DELETE", f"/inventory/hypervisors/{hypervisor_id}", allow_errors=True)
        if secret_id is None:
            # Created but never read back: find it by its unique name, best effort,
            # so the test's own failure is the one reported.
            try:
                leftover = _row_by_name(pw_page, name)
            except (httpx.HTTPError, AssertionError):
                leftover = None
            secret_id = leftover["id"] if leftover else None
        if secret_id and not deleted:
            _api(pw_page, "DELETE", f"/secrets/secrets/{secret_id}", allow_errors=True)


# Bidi characters, built from their code points so the source holds none raw.
PDI = chr(0x2069)  # POP DIRECTIONAL ISOLATE
RLO = chr(0x202E)  # RIGHT-TO-LEFT OVERRIDE

# The left edge and top of each word, in order, found in the text of `root` outside
# every <bdi>, each searched after the one before it (issue #1841).
_WORD_BOXES_JS = """
(root, words) => {
  const boxes = [];
  let next = 0;
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  for (let node = walker.nextNode(); node && next < words.length; node = walker.nextNode()) {
    if (node.parentElement && node.parentElement.closest("bdi")) continue;
    let from = 0;
    while (next < words.length) {
      const at = node.data.indexOf(words[next], from);
      if (at < 0) break;
      const range = document.createRange();
      range.setStart(node, at);
      range.setEnd(node, at + words[next].length);
      const box = range.getBoundingClientRect();
      boxes.push({ word: words[next], left: box.left, top: box.top });
      from = at + words[next].length;
      next++;
    }
  }
  return boxes;
}
"""


def _reads_left_to_right(root, words: list[str]) -> None:
    """Every word of `words` is laid out after the one before it on its line."""
    boxes = root.evaluate(_WORD_BOXES_JS, words)
    assert [b["word"] for b in boxes] == words, boxes
    same_line = [
        (a, b) for a, b in zip(boxes, boxes[1:], strict=False) if abs(a["top"] - b["top"]) < 2
    ]
    assert same_line, boxes
    for a, b in same_line:
        assert a["left"] < b["left"], (a, b)


def test_secret_and_hypervisor_names_with_a_stray_isolate_close_reorder_nothing_outside(pw_page):
    """A stray U+2069 then U+202E in a secret's name and a hypervisor's name stays inside
    the name: the delete confirmation's and the in-use toast's fixed words read left to
    right (OPS-SECRET-25, OPS-SECRET-28, issue #1841).

    jsdom lays nothing out, so only a browser shows the order. The secret is made and
    pointed at through the API; the hypervisor is removed before the secret.
    """
    pw_login(pw_page)
    stamp = int(time.time() * 1000)
    prefix = f"e2e-pw-bidi-{stamp}"
    name = f"{prefix}{PDI}{RLO}-s"
    hypervisor_name = f"e2e-pw-bidi-hv-{stamp}{PDI}{RLO}-h"
    secret_id = None
    hypervisor_id = None
    try:
        secret_id = _api(
            pw_page,
            "POST",
            "/secrets/secrets",
            json={"name": name, "type": "generic", "data": {"k": "v"}},
        ).json()["id"]
        hypervisor_id = _api(
            pw_page,
            "POST",
            "/inventory/hypervisors",
            json={
                "name": hypervisor_name,
                "description": "e2e secrets page bidi",
                "endpoint": "https://mock-hv.example:8006",
                "hypervisor_type": "mock",
                "secret_id": secret_id,
            },
        ).json()["id"]

        pw_page.goto(f"{HOST_BASE_URL}/admin/secrets")
        table_row = pw_page.locator("tr", has_text=prefix)
        expect(table_row).to_have_count(1)
        table_row.get_by_role("button", name=f"Delete secret {name}", exact=True).click()
        confirm = pw_page.locator("dialog[open]")
        expect(confirm).to_have_accessible_name("Delete secret")
        _reads_left_to_right(confirm, ["Its", "value", "is", "erased"])

        pw_click_for_response(
            pw_page,
            confirm.get_by_role("button", name="Delete", exact=True),
            "DELETE",
            f"/api/secrets/secrets/{secret_id}",
            status=409,
        )
        toast = pw_page.locator("[data-rht-toaster] [role='status']").filter(
            has_text="was not deleted"
        )
        expect(toast).to_be_visible()
        _reads_left_to_right(toast, ["uses", "it.", "Point", "it", "at", "another", "secret,"])
        toast.get_by_role("button", name="Dismiss", exact=True).click()
    finally:
        if hypervisor_id:
            _api(pw_page, "DELETE", f"/inventory/hypervisors/{hypervisor_id}", allow_errors=True)
        if secret_id:
            _api(pw_page, "DELETE", f"/secrets/secrets/{secret_id}", allow_errors=True)
