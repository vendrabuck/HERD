"""Playwright e2e: a regular user gives a later end, on the Schedule tab, to a
reservation that keeps a device hidden from them and booked by someone else inside the
added time (RES-PATCH-4, RES-CONFLICT-6, RES-CONFLICT-8).

The user, made for the test, books device A; then the device group that showed it to
them goes, and the admin books A for a later hour. The user opens the reservation from
the Reservations page, types an end past that booking, and saves:

- A is shared: the PATCH answers 200, the page says `Reservation updated`, and the
  stored end is the one typed.
- A is exclusive: the PATCH answers 409, the message reads `Update refused: 1 device is
  booked in this window` and `Hidden device: busy in this window` with no time after it,
  and the stored end stays.

Self-seeds through the API (`editor_lab.Lab`) as the admin. The account persists (auth
has no user delete); the reservations, the groups, and the lab are removed.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx
import pytest
from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, pw_login, pw_token
from .editor_lab import Cleanup, Lab, StackApi

pytestmark = pytest.mark.timeout(240)

WAIT_MS = 30_000
H = timedelta(hours=1)

# A local datetime-local value with no seconds part, built in the page so the
# browser's own time zone decides it (docs/specs/TESTING.md, datetime-local).
_LOCAL_INPUT_JS = """(iso) => {
  const d = new Date(iso);
  const pad = (n) => String(n).padStart(2, '0');
  return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()) +
    'T' + pad(d.getHours()) + ':' + pad(d.getMinutes());
}"""
_LOCAL_TO_ISO_JS = "(local) => new Date(local).toISOString()"


def _instant(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _register_regular_user(suffix: str) -> tuple[str, str]:
    email, password = f"e2e-extend-{suffix}@example.com", f"e2e-extend-{suffix}-pw1!"
    with httpx.Client(verify=False, timeout=30.0) as client:
        resp = client.post(
            f"{HOST_BASE_URL}/api/auth/register",
            json={"email": email, "username": f"e2e-extend-{suffix}", "password": password},
        )
    if resp.status_code == 409:
        pytest.skip("local registration disabled (AUTH_METHOD=ldap); cannot provision a user")
    assert resp.status_code == 201, resp.text
    return email, password


def _book(cleanup: Cleanup, device_id: str, purpose: str, start: datetime, end: datetime) -> dict:
    made = cleanup.api.call(
        "POST",
        "/reservations/",
        json={
            "device_ids": [device_id],
            "purpose": purpose,
            "start_time": start.isoformat(),
            "end_time": end.isoformat(),
        },
    ).json()
    cleanup.reservation_ids.append(made["id"])
    return made


@pytest.mark.parametrize("exclusive", [False, True], ids=["shared", "exclusive"])
def test_a_later_end_with_a_hidden_device_kept(pw_page, pw_contexts, exclusive):
    pw_login(pw_page)
    admin = StackApi(pw_token(pw_page))
    lab = Lab(admin, "hidden-extend")
    email, password = _register_regular_user(lab.suffix)
    page = pw_contexts.new(ignore_https_errors=True).new_page()
    pw_login(page, email, password)
    owner = StackApi(pw_token(page))
    mine, theirs = Cleanup(owner), Cleanup(admin)
    groups: list[str] = []

    def group(path: str, kind: str) -> str:
        made = admin.call("POST", path, json={"name": lab.name(kind)}).json()["id"]
        groups.append(f"{path}/{made}")
        return made

    try:
        lab.build(cables=0)
        # Before anything is booked, so the device is one kind for the whole test.
        admin.call(
            "PUT", f"/inventory/templates/{lab.template_ids[0]}", json={"exclusive": exclusive}
        )
        users = group("/auth/groups", "ug")
        me = owner.call("GET", "/auth/me").json()["id"]
        admin.call("POST", f"/auth/groups/{users}/members/bulk", json={"user_ids": [me]})
        shown = f"/inventory/device-groups/{group('/inventory/device-groups', 'dg')}"
        admin.call("POST", f"{shown}/devices/bulk", json={"device_ids": [lab.a.id]})
        admin.call("POST", f"{shown}/permissions/bulk", json={"user_group_ids": [users]})

        now = datetime.now(timezone.utc)
        purpose = lab.name("res")
        booked = _book(mine, lab.a.id, purpose, now, now + H)
        assert booked["status"] == "ACTIVE", booked
        assert admin.delete(groups.pop()) is None
        seen = owner.call("POST", "/inventory/devices/batch", json={"device_ids": [lab.a.id]})
        assert seen.json()["items"] == []
        _book(theirs, lab.a.id, lab.name("other"), now + 2 * H, now + 3 * H)

        page.goto(f"{HOST_BASE_URL}/reservations")
        page.get_by_role(
            "button", name=f"{booked['id'][:8]}, open reservation: {purpose}", exact=True
        ).click(timeout=WAIT_MS)
        dialog = page.locator("dialog[open]")
        dialog.get_by_role("button", name="Schedule", exact=True).click(timeout=WAIT_MS)
        dialog.get_by_role("button", name="Edit Schedule", exact=True).click()
        local = page.evaluate(_LOCAL_INPUT_JS, (now + 4 * H).isoformat())
        dialog.get_by_label("End time").fill(local)
        with page.expect_response(
            lambda r: (
                r.request.method == "PATCH" and r.url.endswith(f"/reservations/{booked['id']}")
            ),
            timeout=WAIT_MS,
        ) as settled:
            dialog.get_by_role("button", name="Save", exact=True).click()

        stored = _instant(owner.call("GET", f"/reservations/{booked['id']}").json()["end_time"])
        if exclusive:
            assert settled.value.status == 409, settled.value.text()
            assert settled.value.json()["conflicts"] == [{"device_id": lab.a.id}]
            message = page.get_by_text("Update refused: 1 device is booked in this window")
            expect(message).to_be_visible(timeout=WAIT_MS)
            expect(message).to_contain_text("Hidden device: busy in this window")
            expect(message).not_to_contain_text("free from")
            expect(message).not_to_contain_text(lab.a.id)
            assert stored == _instant(booked["end_time"])
        else:
            assert settled.value.status == 200, settled.value.text()
            expect(page.get_by_text("Reservation updated", exact=True)).to_be_visible(
                timeout=WAIT_MS
            )
            assert stored == _instant(page.evaluate(_LOCAL_TO_ISO_JS, local))
    finally:
        # Both callers' reservations before the device they book.
        failures: list[str] = []
        for step in (mine.close, theirs.close):
            try:
                step()
            except AssertionError as exc:
                failures.append(str(exc))
        failures += [r for r in map(admin.delete, reversed(groups)) if r]
        lab.teardown()
        assert not failures, failures
