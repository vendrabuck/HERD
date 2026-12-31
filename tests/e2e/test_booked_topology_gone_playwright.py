"""Playwright e2e: what a person reads on a reservation whose topology was deleted while it
was being booked (issue #2553, RES-TOPO-9, RES-FORK-22).

The reservation and its topology are real. The refusal is written into the answers the
browser gets, in the shape the server gives it: on a stack only a delete that asked
reservations just before the booking was stored leaves this state, a moment a test cannot
choose. That the server stores and answers it is pinned in
`services/reservations/tests/test_booked_revision.py` and `test_booked_revision_live_pg.py`,
and over the stack, with the topology's row deleted, in
`tests/integration/test_dynamic_resources.py`.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from playwright.sync_api import expect

from .conftest import HOST_BASE_URL, pw_login, pw_token
from .editor_lab import Cleanup, Lab, StackApi, device_node

pytestmark = pytest.mark.timeout(240)

WAIT_MS = 30_000


def test_the_wiring_tab_says_the_topology_was_deleted_and_what_to_do(pw_page):
    page = pw_page
    pw_login(page)
    api = StackApi(pw_token(page))
    lab = Lab(api, "topogone")
    cleanup = Cleanup(api)
    try:
        lab.build(cables=0)
        canvas = {"nodes": [device_node("n-a", lab.a, 200, 240)], "edges": []}
        topology_id = cleanup.topology(lab.name("topo"), canvas)
        now = datetime.now(timezone.utc)
        purpose = lab.name("res")
        rid = api.call(
            "POST",
            "/reservations/",
            json={
                "device_ids": [lab.a.id],
                "topology_id": topology_id,
                "purpose": purpose,
                "start_time": now.isoformat(),
                "end_time": (now + timedelta(hours=1)).isoformat(),
            },
        ).json()["id"]
        cleanup.reservation_ids.append(rid)
        refusal = {
            "reason": "topology_gone",
            "retrying": False,
            "ports": [],
            "other_ports": 0,
            "refused_at": now.isoformat(),
        }

        def refused(route) -> None:
            answer = route.fetch()
            body = answer.json()
            for shown in body.get("items", [body]):
                if shown.get("id") == rid:
                    shown["wiring_refusal"] = refusal
            route.fulfill(response=answer, json=body)

        def reads_a_reservation(url: str) -> bool:
            path = url.split("?")[0].rstrip("/")
            return path.endswith(("/api/reservations", f"/api/reservations/{rid}"))

        page.route(reads_a_reservation, refused)
        page.goto(f"{HOST_BASE_URL}/reservations")
        entry = page.locator("tr", has_text=purpose)
        expect(entry).to_be_visible(timeout=WAIT_MS)
        entry.click()

        dialog = page.locator("dialog[open]")
        expect(dialog).to_contain_text("Wiring was not set up for this reservation.")
        dialog.get_by_role("button", name="Wiring", exact=True).click()
        expect(dialog).to_contain_text(
            "The topology this reservation was booked from was deleted. "
            "HERD does not keep trying by itself. "
            "Release this reservation and book again from another topology."
        )
        expect(dialog.get_by_role("button", name="Edit topology")).to_be_disabled()
    finally:
        try:
            cleanup.close()
        finally:
            lab.teardown()
