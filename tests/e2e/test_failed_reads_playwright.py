"""Playwright e2e: a read that failed is shown as failed, with Retry (#2398, #2399, #2400).

The browser answers one read of a screen with a 503 of its own; everything else reaches the
stack. Then the route is taken away and Retry reaches the stack too.

- The signed-in account (IAM-UI-17): the header says that the account could not be read
  while an admin's Administration menu is missing, and Retry brings the menu back without a
  reload.
- The purpose categories (RES-PURPOSE-2): the dialog of a classified reservation shows the
  stored category, never `Unclassified`, while the list of categories fails.
- The commands of a dry-run (CFG-UI-6): the AI change review says that they could not be
  loaded, never `No commands recorded.`, and Confirm and apply waits for them. No device
  and no model is asked: the browser answers the assistant's turn, the job, and the
  commands itself.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from playwright.sync_api import expect

from .conftest import (
    HOST_BASE_URL,
    log_cleanup_failure,
    pw_api,
    pw_login,
    pw_refuse_preference_writes,
)

pytestmark = pytest.mark.timeout(180)

WAIT_MS = 15_000
DETAIL = "injected by the failed-reads e2e test"
JOB_ID = "11111111-2222-4333-8444-555555555555"
RUN_ID = "66666666-7777-4888-8999-000000000000"


def _refuse(route) -> None:
    route.fulfill(status=503, json={"detail": DETAIL})


@pytest.fixture
def booked(pw_page):
    """The admin's own PENDING reservation of one device, days ahead, classified."""
    pw_login(pw_page)
    listed = pw_api(pw_page, "GET", "/inventory/devices?limit=100&dut_only=true").json()["items"]
    physical = [d for d in listed if d["topology_type"] == "PHYSICAL" and d["status"] != "OFFLINE"]
    if not physical:
        pytest.skip("no physical device to reserve")
    categories = pw_api(pw_page, "GET", "/reservations/purpose-categories").json()["categories"]
    start = datetime.now(timezone.utc) + timedelta(days=40)
    reservation = pw_api(
        pw_page,
        "POST",
        "/reservations/",
        json={
            "device_ids": [physical[0]["id"]],
            "purpose": f"e2e failed read {uuid.uuid4().hex[:8]}",
            "purpose_category": categories[0],
            "start_time": start.isoformat(),
            "end_time": (start + timedelta(hours=1)).isoformat(),
        },
    ).json()
    try:
        yield reservation
    finally:
        cancelled = pw_api(
            pw_page, "DELETE", f"/reservations/{reservation['id']}", allow_errors=True
        )
        log_cleanup_failure("reservation", reservation["id"], cancelled)


def _open_dialog(page, reservation: dict):
    """The reservation's dialog, from the list searched down to it."""
    page.goto(f"{HOST_BASE_URL}/reservations")
    page.get_by_label("Search reservations", exact=True).fill(reservation["purpose"])
    name = f"{reservation['id'][:8]}, open reservation: {reservation['purpose']}"
    page.get_by_role("button", name=name, exact=True).click(timeout=WAIT_MS)
    dialog = page.locator("dialog[open]")
    expect(dialog).to_have_accessible_name("Reservation", timeout=WAIT_MS)
    return dialog


def test_an_admin_gets_the_menu_back_with_retry(pw_page):
    page = pw_page
    pw_login(page)
    menu = page.get_by_role("button", name="Administration", exact=True)
    expect(menu).to_be_visible(timeout=WAIT_MS)

    page.route("**/api/auth/me", _refuse)
    page.reload()
    # The alert waits for the request and for the page's one automatic retry of it.
    alert = page.get_by_role("alert").filter(has_text="Could not load your account.")
    expect(alert).to_contain_text(DETAIL, timeout=WAIT_MS)
    expect(menu).to_have_count(0)

    page.unroute("**/api/auth/me", _refuse)
    alert.get_by_role("button", name="Retry loading your account", exact=True).click()
    expect(menu).to_be_visible(timeout=WAIT_MS)
    expect(alert).to_have_count(0)


def test_a_classified_reservation_reads_as_classified_while_the_list_fails(pw_page, booked):
    page = pw_page
    # The search `_open_dialog` types must not be saved for the shared admin.
    pw_refuse_preference_writes(page)
    url = "**/api/reservations/purpose-categories"
    page.route(url, _refuse)
    dialog = _open_dialog(page, booked)
    select = dialog.get_by_role("combobox", name="Purpose category", exact=True)
    expect(select).to_have_value(booked["purpose_category"], timeout=WAIT_MS)
    alert = dialog.get_by_role("alert").filter(has_text="Could not load the purpose categories.")
    expect(alert).to_contain_text(DETAIL, timeout=WAIT_MS)
    expect(select).to_have_value(booked["purpose_category"])

    page.unroute(url, _refuse)
    alert.get_by_role("button", name="Retry loading the purpose categories", exact=True).click()
    expect(alert).to_have_count(0, timeout=WAIT_MS)
    expect(select).to_have_value(booked["purpose_category"])
    # Unclassified, the stored one, and the others of the list.
    assert select.locator("option").count() > 2


def test_the_review_never_says_no_commands_when_they_could_not_be_read(pw_page, booked):
    page = pw_page
    pw_refuse_preference_writes(page)
    now = datetime.now(timezone.utc).isoformat()
    device_id = booked["device_ids"][0]
    turn = {
        "answer": "A dry-run is scheduled.",
        "model": "none",
        "input_tokens": 1,
        "output_tokens": 1,
        "stop_reason": "end_turn",
        "tool_calls": [],
        "tool_iterations": 1,
        "conversation_id": str(uuid.uuid4()),
        "pending_apply": {
            "job_id": JOB_ID,
            "version_id": str(uuid.uuid4()),
            "device_id": device_id,
            "dry_run": True,
            "scheduled_for": now,
        },
    }
    job = {
        "id": JOB_ID,
        "device_id": device_id,
        "version_id": turn["pending_apply"]["version_id"],
        "scheduled_for": now,
        "reservation_id": booked["id"],
        "dry_run": True,
        "status": "success",
        "run_id": RUN_ID,
        "error": None,
        "created_by": booked["user_id"],
        "author_name": "e2e",
        "created_at": now,
        "fired_at": now,
    }
    command = {
        "id": str(uuid.uuid4()),
        "run_id": RUN_ID,
        "seq": 1,
        "command": "vlan 200",
        "response": "",
        "exit_status": "simulated",
    }
    page.route(
        "**/api/ai/status",
        lambda route: route.fulfill(json={"enabled": True, "recipe_authoring": False}),
    )
    page.route(
        "**/assistant/stream",
        lambda route: route.fulfill(
            headers={"Content-Type": "text/event-stream"},
            body=f"event: done\ndata: {json.dumps(turn)}\n\n",
        ),
    )
    page.route(f"**/api/inventory/apply-jobs/{JOB_ID}", lambda route: route.fulfill(json=job))
    commands = f"**/api/execution/runs/{RUN_ID}/commands"
    page.route(commands, _refuse)

    dialog = _open_dialog(page, booked)
    dialog.get_by_role("button", name="AI Assistant", exact=True).click()
    page.get_by_test_id("assistant-input").fill("Add VLAN 200.")
    page.get_by_test_id("assistant-send").click()
    review = page.get_by_role("dialog", name="Review AI-proposed change", exact=True)
    expect(review.get_by_text("Dry-run succeeded.", exact=True)).to_be_visible(timeout=WAIT_MS)
    alert = review.get_by_role("alert").filter(has_text="Could not load the captured commands.")
    expect(alert).to_contain_text(DETAIL, timeout=WAIT_MS)
    expect(review.get_by_text("No commands recorded.", exact=False)).to_have_count(0)
    confirm = review.get_by_role("button", name="Confirm and apply", exact=True)
    expect(confirm).to_be_disabled()

    page.unroute(commands, _refuse)
    page.route(commands, lambda route: route.fulfill(json=[command]))
    alert.get_by_role("button", name="Retry loading the captured commands", exact=True).click()
    expect(review.get_by_text("vlan 200", exact=True)).to_be_visible(timeout=WAIT_MS)
    expect(alert).to_have_count(0)
    expect(confirm).to_be_enabled()
