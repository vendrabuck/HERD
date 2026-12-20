"""Playwright e2e test: the Reservations list and a refused update show names (issue #2140).

A regular user, registered for this run and granted two lab devices through a user group
and a device group, owns two reservations, each booked from its own topology:

- an ACTIVE one on device a, whose topology keeps its name;
- a CANCELLED one on device b, whose topology an admin deleted after the cancel.

The list's Topology column shows the first topology's NAME and, for the second,
`Deleted topology`; the Type column holds PHYSICAL; no cell shows 8 characters of a
topology id (RES-LIST-15). The test waits for a names read to
`/api/cabling/topologies` that carries both topology ids (TOPO-LIST-7); it does not
count the reads, which the page's vitest test does.

An admin books device a for the hour after the ACTIVE reservation ends. The user
extends the ACTIVE reservation past that booking in its Schedule tab; the save is
refused, and the toast leads with `Update refused: 1 device is booked in this window`,
then names device a by its name with when it is free again; it never shows the server's
`Time conflict` sentence or the device's id (RES-CONFLICT-8).

Everything is created here through the API (`tests/e2e/editor_lab.py`: a no-op
Management driver, templates, two PHYSICAL devices with no cables). Times are rendered
in the browser's own zone (the issue #1100 trap). Teardown cancels every reservation,
deletes the topologies through the checked helper, then the groups, and the lab. The
auth service has no user delete, so the throwaway account stays, inert, under a unique
name.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, pw_login, pw_token
from .editor_lab import Cleanup, Lab, StackApi

pytestmark = pytest.mark.timeout(240)

WAIT_MS = 15_000
_LOCALE_JS = "(iso) => new Date(iso).toLocaleString()"
_LOCAL_INPUT_JS = """(iso) => {
  const d = new Date(iso);
  const pad = (n) => String(n).padStart(2, '0');
  return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()) +
    'T' + pad(d.getHours()) + ':' + pad(d.getMinutes());
}"""


def _register_user(admin: StackApi, suffix: str) -> tuple[str, str, str]:
    """A fresh ordinary account; (email, password, id)."""
    username = f"e2enames{suffix}"[:32]
    email = f"{username}@example.com"
    password = "pw-e2e-names-password"
    admin.call(
        "POST",
        "/auth/register",
        json={"username": username, "email": email, "password": password},
    )
    with httpx.Client(base_url=f"{HOST_BASE_URL}/api", verify=False, timeout=30.0) as client:
        resp = client.post("/auth/login", json={"email": email, "password": password})
        assert resp.status_code == 200, resp.status_code
        token = resp.json()["access_token"]
        me = client.get("/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert me.status_code == 200, me.text
    return email, password, me.json()["id"]


def _user_api(email: str, password: str) -> StackApi:
    with httpx.Client(base_url=f"{HOST_BASE_URL}/api", verify=False, timeout=30.0) as client:
        resp = client.post("/auth/login", json={"email": email, "password": password})
        assert resp.status_code == 200, resp.status_code
        return StackApi(resp.json()["access_token"])


@pytest.fixture
def owned(pw_page):
    """The lab, the user, and the user's three reservations; torn down after."""
    pw_login(pw_page)
    token = pw_token(pw_page)
    assert token, "no access token in localStorage after the sign-in"
    admin = StackApi(token)
    lab = Lab(admin, "names")
    admin_cleanup = Cleanup(admin)
    suffix = uuid.uuid4().hex[:10]
    group_ids: dict[str, str] = {}
    user_cleanup: Cleanup | None = None
    try:
        lab.build(cables=0)
        email, password, user_id = _register_user(admin, suffix)
        group_ids["user"] = admin.call(
            "POST", "/auth/groups", json={"name": f"e2e-names-ug-{suffix}", "description": "e2e"}
        ).json()["id"]
        admin.call(
            "POST", f"/auth/groups/{group_ids['user']}/members/bulk", json={"user_ids": [user_id]}
        )
        group_ids["device"] = admin.call(
            "POST",
            "/inventory/device-groups",
            json={"name": f"e2e-names-dg-{suffix}", "description": "e2e"},
        ).json()["id"]
        admin.call(
            "POST",
            f"/inventory/device-groups/{group_ids['device']}/devices/bulk",
            json={"device_ids": [lab.a.id, lab.b.id]},
        )
        admin.call(
            "POST",
            f"/inventory/device-groups/{group_ids['device']}/permissions/bulk",
            json={"user_group_ids": [group_ids["user"]]},
        )

        user = _user_api(email, password)
        user_cleanup = Cleanup(user)
        kept_name = lab.name("kept-topology")
        kept = user_cleanup.topology(kept_name)
        gone = user_cleanup.topology(lab.name("gone-topology"))
        now = datetime.now(timezone.utc)

        def book(device_id, topology_id, start, end, purpose):
            reservation = user.call(
                "POST",
                "/reservations/",
                json={
                    "device_ids": [device_id],
                    "topology_id": topology_id,
                    "purpose": purpose,
                    "start_time": start.isoformat(),
                    "end_time": end.isoformat(),
                },
            ).json()
            user_cleanup.reservation_ids.append(reservation["id"])
            return reservation

        active = book(lab.a.id, kept, now, now + timedelta(hours=1), lab.name("active"))
        assert active["status"] == "ACTIVE", active["status"]
        cancelled = book(
            lab.b.id, gone, now + timedelta(hours=3), now + timedelta(hours=4), lab.name("gone")
        )
        user.call("DELETE", f"/reservations/{cancelled['id']}")
        user_cleanup.reservation_ids.remove(cancelled["id"])
        # The admin deletes the cancelled reservation's topology: the row keeps its id.
        refusal = admin.delete(f"/cabling/topologies/{gone}")
        assert refusal is None, refusal
        user_cleanup.topology_ids.remove(gone)

        # Another booking of device a in the hour after the ACTIVE one ends.
        blocker = admin.call(
            "POST",
            "/reservations/",
            json={
                "device_ids": [lab.a.id],
                "purpose": lab.name("blocker"),
                "start_time": (now + timedelta(hours=1, minutes=5)).isoformat(),
                "end_time": (now + timedelta(hours=2)).isoformat(),
            },
        ).json()
        admin_cleanup.reservation_ids.append(blocker["id"])

        yield {
            "email": email,
            "password": password,
            "lab": lab,
            "kept": kept,
            "kept_name": kept_name,
            "gone": gone,
            "active": active,
            "cancelled": cancelled,
            "blocker": blocker,
        }
    finally:
        failures: list[str] = []
        for closer in (user_cleanup, admin_cleanup):
            if closer is None:
                continue
            try:
                closer.close()
            except Exception as exc:
                failures.append(f"{type(exc).__name__}: {exc}")
        if "device" in group_ids:
            refusal = admin.delete(f"/inventory/device-groups/{group_ids['device']}")
            if refusal:
                failures.append(refusal)
        if "user" in group_ids:
            refusal = admin.delete(f"/auth/groups/{group_ids['user']}")
            if refusal:
                failures.append(refusal)
        try:
            lab.teardown()
        except Exception as exc:
            failures.append(f"{type(exc).__name__}: {exc}")
        if failures:
            raise AssertionError("teardown left objects behind: " + "; ".join(failures))


def _row(page, reservation: dict):
    name = f"{reservation['id'][:8]}, open reservation: {reservation['purpose']}"
    return page.locator("table tbody tr").filter(
        has=page.get_by_role("button", name=name, exact=True)
    )


def _cell(page, reservation: dict, heading: str):
    headers = [h.strip().lower() for h in page.get_by_role("columnheader").all_inner_texts()]
    return _row(page, reservation).locator("td").nth(headers.index(heading.lower()))


def test_a_regular_user_reads_the_topology_name_and_a_deleted_one_in_words(pw_page, owned):
    page = pw_page
    page.context.clear_cookies()
    page.goto(f"{HOST_BASE_URL}/login")
    page.evaluate("() => localStorage.clear()")
    pw_login(page, owned["email"], owned["password"])

    with page.expect_response(
        lambda r: (
            r.request.method == "GET" and "/api/cabling/topologies?" in r.url and "id=" in r.url
        ),
        timeout=WAIT_MS,
    ) as names_read:
        page.goto(f"{HOST_BASE_URL}/reservations")
    asked = httpx.URL(names_read.value.url).params.get_list("id")
    assert set(asked) == {owned["kept"], owned["gone"]}, asked

    headers = [h.strip() for h in page.get_by_role("columnheader").all_inner_texts()]
    lowered = [h.lower() for h in headers]
    assert "topo id" not in lowered, headers
    assert lowered.index("type") == lowered.index("topology") + 1, headers

    expect(_cell(page, owned["active"], "Topology")).to_have_text(
        owned["kept_name"], timeout=WAIT_MS
    )
    expect(_cell(page, owned["active"], "Topology")).to_have_attribute("title", owned["kept_name"])
    expect(_cell(page, owned["cancelled"], "Topology")).to_have_text(
        "Deleted topology", timeout=WAIT_MS
    )
    expect(_cell(page, owned["active"], "Type")).to_have_text("PHYSICAL")
    table_text = page.locator("table").inner_text()
    assert owned["kept"][:8] not in table_text
    assert owned["gone"][:8] not in table_text


def test_a_regular_users_refused_extension_names_the_busy_device(pw_page, owned):
    page = pw_page
    page.context.clear_cookies()
    page.goto(f"{HOST_BASE_URL}/login")
    page.evaluate("() => localStorage.clear()")
    pw_login(page, owned["email"], owned["password"])
    lab = owned["lab"]
    active = owned["active"]
    blocker = owned["blocker"]

    page.goto(f"{HOST_BASE_URL}/reservations")
    open_name = f"{active['id'][:8]}, open reservation: {active['purpose']}"
    page.get_by_role("button", name=open_name, exact=True).click()
    detail = page.locator("dialog[open]")
    expect(detail).to_have_accessible_name("Reservation", timeout=WAIT_MS)
    detail.get_by_role("button", name="Schedule", exact=True).click()
    detail.get_by_role("button", name="Edit Schedule", exact=True).click()
    later_end = datetime.fromisoformat(blocker["end_time"].replace("Z", "+00:00")) + timedelta(
        minutes=30
    )
    detail.get_by_label("End time").fill(page.evaluate(_LOCAL_INPUT_JS, later_end.isoformat()))

    with page.expect_response(
        lambda r: (
            r.request.method == "PATCH" and r.url.endswith(f"/api/reservations/{active['id']}")
        ),
        timeout=WAIT_MS,
    ) as refused:
        detail.get_by_role("button", name="Save", exact=True).click()
    assert refused.value.status == 409, refused.value.status

    free_from = "free from " + page.evaluate(_LOCALE_JS, blocker["end_time"])
    toast = page.get_by_role("status").filter(has_text="Update refused")
    expect(toast).to_contain_text(
        "Update refused: 1 device is booked in this window", timeout=WAIT_MS
    )
    # The name is operator text, held between U+2068 and U+2069 (issue #1854).
    expect(toast).to_contain_text(f"\u2068{lab.a.name}\u2069: busy in this window, {free_from}")
    text = toast.inner_text()
    assert "Time conflict" not in text, text
    assert lab.a.id not in text and lab.a.id[:8] not in text, text
