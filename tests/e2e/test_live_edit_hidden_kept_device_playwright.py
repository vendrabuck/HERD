"""Playwright e2e: live edit takes a device off a regular user's reservation while the
device that stays is hidden from them (issue #2281, RES-PATCH-7, TOPO-UIFORK-2).

A regular user made for the test books two cabled devices, A and B, on a topology of
theirs that draws both with a line; then the device group that showed them A goes. In
live edit B is deleted with the keyboard and the canvas committed. The Commit's last
request is the PATCH of the reservation's devices, which names A: it answers 200. Read
back through the API the reservation holds A alone, no wire is left, and B is AVAILABLE.

Self-seeds through the API (`editor_lab.Lab`) as the admin. The account persists (auth
has no user delete); the reservation, the topology, the groups, and the lab are removed.
"""

from __future__ import annotations

import re

import httpx
import pytest
from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, pw_login, pw_token
from .editor_checks import pointer_target, wait_canvas_ready
from .editor_lab import Cleanup, Lab, StackApi, device_node, line

pytestmark = pytest.mark.timeout(240)

WAIT_MS = 30_000


def _register_regular_user(suffix: str) -> tuple[str, str]:
    email, password = f"e2e-2281-{suffix}@example.com", f"e2e-2281-{suffix}-pw1!"
    with httpx.Client(verify=False, timeout=30.0) as client:
        resp = client.post(
            f"{HOST_BASE_URL}/api/auth/register",
            json={"email": email, "username": f"e2e-2281-{suffix}", "password": password},
        )
    if resp.status_code == 409:
        pytest.skip("local registration disabled (AUTH_METHOD=ldap); cannot provision a user")
    assert resp.status_code == 201, resp.text
    return email, password


def test_a_device_leaves_in_one_commit_while_the_one_kept_is_hidden_from_its_holder(
    pw_page, pw_contexts
):
    pw_login(pw_page)
    admin = StackApi(pw_token(pw_page))
    lab = Lab(admin, "hidden-kept")
    email, password = _register_regular_user(lab.suffix)
    page = pw_contexts.new(ignore_https_errors=True).new_page()
    pw_login(page, email, password)
    owner = StackApi(pw_token(page))
    cleanup = Cleanup(owner)
    groups: list[str] = []

    def group(path: str, kind: str) -> str:
        made = admin.call("POST", path, json={"name": lab.name(kind)}).json()["id"]
        groups.append(f"{path}/{made}")
        return made

    try:
        lab.build(cables=1)
        users = group("/auth/groups", "ug")
        me = owner.call("GET", "/auth/me").json()["id"]
        admin.call("POST", f"/auth/groups/{users}/members/bulk", json={"user_ids": [me]})
        for side, device in (("b", lab.b), ("a", lab.a)):
            shown = group("/inventory/device-groups", f"dg-{side}")
            path = f"/inventory/device-groups/{shown}"
            admin.call("POST", f"{path}/devices/bulk", json={"device_ids": [device.id]})
            admin.call("POST", f"{path}/permissions/bulk", json={"user_group_ids": [users]})
        topology_id = cleanup.topology(
            lab.name("topo"),
            {
                "nodes": [
                    device_node("n-a", lab.a, 200, 340),
                    device_node("n-b", lab.b, 520, 340),
                ],
                "edges": [
                    line(
                        "e-ab",
                        ("n-a", lab.a.ports[0], "right"),
                        ("n-b", lab.b.ports[0], "left"),
                        "L1",
                    )
                ],
            },
        )
        rid = cleanup.reservation([lab.a.id, lab.b.id], topology_id, lab.name("res"))
        assert owner.call("GET", f"/reservations/{rid}").json()["status"] == "ACTIVE"
        assert len(owner.call("GET", f"/reservations/{rid}/fork").json()["connections"]) == 1

        # Device A is hidden from the reservation's holder: its device group goes.
        assert admin.delete(groups.pop()) is None
        seen = owner.call("POST", "/inventory/devices/batch", json={"device_ids": [lab.a.id]})
        assert seen.json()["items"] == []

        page.goto(f"{HOST_BASE_URL}/topology/{topology_id}?reservationId={rid}")
        wait_canvas_ready(page)
        nodes = page.locator(".react-flow__node")
        expect(nodes).to_have_count(2)
        node_b = page.locator('.react-flow__node[data-id="n-b"]')
        page.mouse.click(*pointer_target(node_b))
        expect(node_b).to_have_class(re.compile(r"\bselected\b"))
        page.keyboard.press("Delete")
        expect(nodes).to_have_count(1)

        commit = page.get_by_role("button", name="Commit to reservation", exact=True)
        with page.expect_response(
            lambda r: r.request.method == "PATCH" and r.url.endswith(f"/reservations/{rid}"),
            timeout=WAIT_MS,
        ) as settled:
            commit.click(timeout=WAIT_MS)
        assert settled.value.status == 200, settled.value.text()
        expect(page.get_by_text("Fork saved as v2", exact=True)).to_be_visible(timeout=WAIT_MS)
        expect(commit).to_be_enabled(timeout=WAIT_MS)
        expect(page.get_by_text("still on the reservation")).to_have_count(0)

        reservation = owner.call("GET", f"/reservations/{rid}").json()
        assert reservation["device_ids"] == [lab.a.id]
        assert owner.call("GET", f"/reservations/{rid}/fork").json()["connections"] == []
        assert admin.call("GET", f"/inventory/devices/{lab.b.id}").json()["status"] == "AVAILABLE"
    finally:
        try:
            cleanup.close()
        finally:
            refusals = [r for r in map(admin.delete, reversed(groups)) if r]
            lab.teardown()
            assert not refusals, refusals
