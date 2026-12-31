"""Integration tests for ROADMAP #16 iter 2 (AI assistant tool-use loop).

Two scenarios are exercised against the live stack:

1. The execution-service auth change: non-admin callers must supply a
   reservation_id they own; unscoped /runs queries stay admin-only. No
   AI provider configuration required.

2. The full assistant loop end-to-end: stack uses the real AIClient
   against the configured provider (anthropic or openai_compat), the
   real ToolDispatcher hits the real inventory service, and the response
   shape carries the new tool_calls / tool_iterations fields. Skipped
   without an AI provider configured (no AI_API_KEY for anthropic, no
   AI_BASE_URL for openai_compat) because it makes a real model call.

The second test catches the failure modes unit tests cannot: wrong
service URLs, Traefik path-prefix mismatches, real inventory rejecting
the JWT, and the live SDK message shape diverging from our fixtures.

The tests that judge the model's own tool-call choices carry
`@pytest.mark.ai_model` (issue #1270): `make test-integration` leaves them out
and `make test-integration-ai` runs them without -x, so one miss by a small
local model cannot stop the rest of the integration suite. The non-owner 404
test is not marked: its answer is decided before any model call.
tests/unit/test_ai_model_marker_wiring.py pins the marking rule.

Since issue #1408 the stacks that decide a result run on the scripted AI mock
(tests/integration/_ai_helpers.py). There the `ai_model` tests skip (a script has
no choices to judge), and the three `*_on_the_mock` tests below drive the same
loop deterministically: the question carries a `herd-ai-mock:` directive, the mock
makes the scripted tool calls, the product dispatches each to the real services,
and the mock's next step reads the real tool result, so the exact tool sequence and
answer prove that every result made the round trip. No gate runs the `ai_model`
tests any more; they are the opt-in `make test-integration-ai`.
"""

import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from _ai_helpers import (
    ai_mock_module,
    ai_mock_settings,
    ai_provider_configured,
    require_ai_mock,
    skip_on_ai_mock,
)
from conftest import _psql

pytestmark = pytest.mark.asyncio

# Hand-mirrored from services/inventory/app/routers/apply_jobs.py (schedule_apply_job):
# the 422 a dry run of a driver without `supports_dry_run` gets.
DRY_RUN_UNSUPPORTED_DETAIL = (
    "this driver does not advertise dry-run support; "
    "refuse to fire a dry-run that would hit the wire"
)


# --- Execution auth change (no AI key required) ---


async def test_execution_runs_unscoped_query_rejects_non_admin(user_client):
    """GET /execution/runs without a reservation_id is admin-only.

    Iter 2 opened the route to non-admin reservation owners, but only when a
    reservation_id filter is supplied. The unscoped listing must still 403.
    """
    resp = await user_client.get("/execution/runs")
    assert resp.status_code == 403
    assert "admin" in resp.json().get("detail", "").lower()


async def test_execution_runs_with_unowned_reservation_id_rejects_non_admin(
    user_client,
):
    """A non-admin who does not own the reservation_id they pass gets 403.

    Reservations the user did not create return 404 to them, so the
    execution service's cross-service ownership check returns False and the
    auth dep raises 403.
    """
    bogus_reservation = str(uuid.uuid4())
    resp = await user_client.get(f"/execution/runs?reservation_id={bogus_reservation}")
    assert resp.status_code == 403


async def test_execution_runs_admin_still_allowed(admin_client):
    """Admin path is unchanged: list without filter still works."""
    resp = await admin_client.get("/execution/runs")
    assert resp.status_code == 200
    assert "items" in resp.json()


# --- Full assistant loop against live Anthropic + live services ---


@pytest.fixture
async def admin_reservation(admin_client, fresh_device):
    """Create a one-hour reservation on a fresh device and clean up after."""
    now = datetime.now(timezone.utc)
    body = {
        "device_ids": [fresh_device["id"]],
        "purpose": "iter2 assistant integration",
        "start_time": now.isoformat(),
        "end_time": (now + timedelta(hours=1)).isoformat(),
    }
    create = await admin_client.post("/reservations/", json=body)
    assert create.status_code == 201, create.text
    reservation = create.json()
    try:
        yield reservation, fresh_device
    finally:
        if reservation["status"] in ("ACTIVE", "PENDING", "PENDING_PROVISION"):
            await admin_client.delete(f"/reservations/{reservation['id']}")


# Live model call: the httpx client below allows 120s. Override the global
# pytest --timeout=30 so the slow-but-legitimate assistant loop is not
# strangled; the client timeout remains the real guard.
@pytest.mark.timeout(150)
@pytest.mark.ai_model
async def test_assistant_loop_response_shape_against_live_stack(
    base_url, admin_token, admin_reservation
):
    """End-to-end: hit /api/ai/reservations/{id}/assistant and assert the
    iter-2 response shape lands. Asks a question whose answer plausibly
    requires a tool call so the loop mechanics are exercised, but the
    assertion is on the response shape, not on model wording or tool count
    (the model is non-deterministic).
    """
    skip_on_ai_mock()
    if not ai_provider_configured():
        pytest.skip("AI provider not configured on this host; live assistant loop not exercised")

    reservation, device = admin_reservation
    question = (
        f"What is the current configuration of device {device['id']}? "
        "If no configuration exists yet, say so."
    )

    async with httpx.AsyncClient(verify=False, timeout=120.0) as client:
        status_resp = await client.get(f"{base_url}/ai/status")
        if not status_resp.json().get("enabled"):
            pytest.skip(
                "Host AI vars are set but /api/ai/status reports disabled; "
                "recreate the container: `docker compose up -d ai-orchestrator`."
            )

        resp = await client.post(
            f"{base_url}/ai/reservations/{reservation['id']}/assistant",
            json={"question": question},
            headers={"Authorization": f"Bearer {admin_token}"},
        )

    assert resp.status_code != 503, f"503 despite enabled=true: {resp.text}"
    assert resp.status_code == 200, f"expected 200, got {resp.status_code}: {resp.text}"

    body = resp.json()
    # Iter-2 response shape
    assert "answer" in body and isinstance(body["answer"], str) and body["answer"]
    assert "tool_calls" in body and isinstance(body["tool_calls"], list)
    assert "tool_iterations" in body and isinstance(body["tool_iterations"], int)
    assert body["tool_iterations"] >= 1
    assert body["stop_reason"]
    assert isinstance(body["input_tokens"], int) and body["input_tokens"] > 0
    assert isinstance(body["output_tokens"], int) and body["output_tokens"] > 0

    # If the model used any tools, validate each call summary's shape.
    for call in body["tool_calls"]:
        assert call["name"] in {
            "get_device",
            "get_device_ports",
            "get_device_current_config",
            "list_device_config_history",
            "get_device_config_schema",
            "find_path",
            "list_executions_for_reservation",
            "propose_config_change",
            "schedule_config_apply",
            # ADR 0015 documentation tools: advertised whenever the image
            # carries the manual, so they can show up on any question.
            "search_docs",
            "read_doc",
        }
        assert "arguments_summary" in call
        assert isinstance(call["duration_ms"], int)
        # error is nullable; only assert key presence
        assert "error" in call


# Live model call with a multi-step write flow: the httpx client below allows
# 180s. Override the global pytest --timeout=30 so it is not strangled; the
# client timeout remains the real guard.
@pytest.mark.timeout(210)
@pytest.mark.ai_model
async def test_assistant_write_flow_discovers_schema_first(
    base_url, admin_token, admin_reservation
):
    """Branch-2 contract: when the user asks for a config change, the model
    must call get_device_config_schema before propose_config_change. If it goes
    on to schedule_config_apply and that call succeeds, the response must
    surface a non-null pending_apply (dry_run true) for the frontend's
    confirmation modal, unless the outcome of another schedule call is not
    known; if no schedule call succeeded, pending_apply must be null. A refused
    schedule attempt is a legal outcome, not a failure: the fixture device's
    schema may not accept what the model proposes.

    Skipped without an AI provider AND without write tools enabled (the latter
    is read from the test runner's env, which must match the ai-orchestrator
    container's env via .env).
    """
    import os

    skip_on_ai_mock()
    if not ai_provider_configured():
        pytest.skip("AI provider not configured on this host")
    if os.environ.get("AI_WRITE_TOOLS_ENABLED", "").lower() not in {"1", "true", "yes"}:
        pytest.skip("AI_WRITE_TOOLS_ENABLED not set on test runner; cannot assert write flow")

    reservation, device = admin_reservation
    question = (
        f"Set the hostname on device {device['id']} to demo-fw-1. "
        "Use the device's config schema to format the payload."
    )

    async with httpx.AsyncClient(verify=False, timeout=180.0) as client:
        status_resp = await client.get(f"{base_url}/ai/status")
        if not status_resp.json().get("enabled"):
            pytest.skip("ai-orchestrator reports disabled; container env may not match runner env")

        resp = await client.post(
            f"{base_url}/ai/reservations/{reservation['id']}/assistant",
            json={"question": question},
            headers={"Authorization": f"Bearer {admin_token}"},
        )

    assert resp.status_code == 200, f"expected 200, got {resp.status_code}: {resp.text}"
    body = resp.json()

    tool_names = [c["name"] for c in body["tool_calls"]]
    assert "get_device_config_schema" in tool_names, (
        f"model should discover schema before proposing; saw {tool_names}"
    )
    assert "propose_config_change" in tool_names, (
        f"model should call propose_config_change for a hostname change; saw {tool_names}"
    )
    # Schema discovery must precede the first propose attempt.
    first_schema = tool_names.index("get_device_config_schema")
    first_propose = tool_names.index("propose_config_change")
    assert first_schema < first_propose, (
        f"schema discovery ({first_schema}) must come before propose_config_change "
        f"({first_propose}); tool order was {tool_names}"
    )

    # The confirmation modal contract: pending_apply is surfaced if a
    # schedule_config_apply call SUCCEEDED, unless the outcome of another is not
    # known (AI-TURN-3), and never without one. tool_calls records failed attempts
    # too (an inventory 403 or 422 lands in the entry's `error`), and the service
    # appends the scheduled_apply side effect only after inventory accepts the
    # job, so the tool's name alone proves nothing: judge the call's result.
    schedule_calls = [c for c in body["tool_calls"] if c["name"] == "schedule_config_apply"]
    schedule_succeeded = any(c["error"] is None for c in schedule_calls)
    pending = body.get("pending_apply")
    outcome_unknown = any("it is not known whether" in (c["error"] or "") for c in schedule_calls)
    if schedule_succeeded and not outcome_unknown:
        assert pending is not None, (
            "schedule_config_apply succeeded but pending_apply is null; "
            "frontend will not be able to mount the confirmation modal"
        )
        assert pending["dry_run"] is True, "dry_run must default to true"
    elif not schedule_succeeded:
        assert pending is None, (
            "pending_apply is set but no schedule_config_apply call succeeded; "
            "the confirmation modal would point at a job that was never created. "
            f"schedule attempts: {[c['error'] for c in schedule_calls]}"
        )


async def test_assistant_reservation_404_for_non_owner(base_url, user_token, admin_reservation):
    """Iter-1 contract preserved: non-owner gets 404 (not 403) from the assistant.

    The reservation is a REAL one owned by the admin (issue #1147: an unknown id
    alone proved only the unknown-id branch), and the non-owner's answer must be
    byte-identical to an unknown id's, so ownership is not revealed."""
    if not ai_provider_configured():
        pytest.skip("AI provider not configured; assistant endpoint returns 503 anyway")

    reservation, _device = admin_reservation
    bogus = str(uuid.uuid4())
    async with httpx.AsyncClient(verify=False, timeout=30.0) as client:
        resp = await client.post(
            f"{base_url}/ai/reservations/{reservation['id']}/assistant",
            json={"question": "any?"},
            headers={"Authorization": f"Bearer {user_token}"},
        )
        unknown = await client.post(
            f"{base_url}/ai/reservations/{bogus}/assistant",
            json={"question": "any?"},
            headers={"Authorization": f"Bearer {user_token}"},
        )
    assert resp.status_code == 404, resp.text
    assert unknown.status_code == 404, unknown.text
    assert resp.json() == unknown.json(), (resp.text, unknown.text)


@pytest.mark.timeout(120)
async def test_only_the_owner_holds_a_conversation_on_a_reservation(
    base_url, admin_token, user_client, user_token, visible_fresh_device
):
    """AI-CONV-1, AI-CONV-4, AI-PURPOSE-9: the end pass reads every conversation stored
    for a reservation, and that is its owner's alone. A regular user books a device and
    opens a conversation on it; an admin, who may edit and cancel that reservation,
    can neither start a conversation on it (the reservation read is owner-only for
    every role) nor continue the owner's (a conversation is its creator's), so no
    conversation of anyone else is stored for the reservation."""
    if not ai_provider_configured():
        pytest.skip("AI provider not configured; assistant endpoint returns 503 anyway")

    start = datetime.now(timezone.utc) + timedelta(days=2)
    create = await user_client.post(
        "/reservations/",
        json={
            "device_ids": [visible_fresh_device["id"]],
            "purpose": "assistant conversation owner integration",
            "start_time": start.isoformat(),
            "end_time": (start + timedelta(hours=1)).isoformat(),
        },
    )
    assert create.status_code == 201, create.text
    reservation_id = create.json()["id"]
    url = f"{base_url}/ai/reservations/{reservation_id}/assistant"
    try:
        async with httpx.AsyncClient(verify=False, timeout=60.0) as client:
            owner = await client.post(
                url,
                json={"question": "when does my reservation end?"},
                headers={"Authorization": f"Bearer {user_token}"},
            )
            assert owner.status_code == 200, owner.text
            conversation_id = owner.json()["conversation_id"]
            assert conversation_id

            first = await client.post(
                url,
                json={"question": "any?"},
                headers={"Authorization": f"Bearer {admin_token}"},
            )
            assert first.status_code == 404, first.text
            assert first.json()["detail"] == "Reservation not found"

            later = await client.post(
                url,
                json={"question": "any?", "conversation_id": conversation_id},
                headers={"Authorization": f"Bearer {admin_token}"},
            )
            assert later.status_code == 404, later.text
            assert later.json()["detail"] == "Conversation not found"
    finally:
        cancel = await user_client.delete(f"/reservations/{reservation_id}")
        assert cancel.status_code == 204, cancel.text


def _searched_without_reading(resp: httpx.Response) -> bool:
    """The one first-turn shape the docs-lookup test retries (issue #1270).

    True only for a 200 whose tool calls hold at least one `search_docs`, where
    no documentation tool call errored and no `read_doc` of the `herd-manual`
    corpus comes after the first search. That is the model choosing to answer
    from the search results alone, which a small local model sometimes does.
    Every other failing shape (a non-200, zero `search_docs` calls, an erroring
    tool) is the stale-image or empty-registry defect the test exists to catch,
    and is never retried.
    """
    if resp.status_code != 200:
        return False
    calls = resp.json()["tool_calls"]
    names = [c["name"] for c in calls]
    if "search_docs" not in names:
        return False
    if any(c["name"] in {"search_docs", "read_doc"} and c["error"] for c in calls):
        return False
    first_search = names.index("search_docs")
    return not any(
        c["name"] == "read_doc" and "herd-manual" in c["arguments_summary"]
        for c in calls[first_search + 1 :]
    )


# Live model call with a documentation lookup, at most twice: the httpx client
# below allows 180s per turn, so the test allows two turns plus overhead.
# Override the global pytest --timeout=30 for the same reason as the tests
# above; the client timeout remains the real guard.
@pytest.mark.timeout(400)
@pytest.mark.ai_model
async def test_assistant_answers_a_herd_how_to_from_the_manual(
    base_url, admin_token, admin_reservation
):
    """ADR 0015 (issue #31): a question about HERD itself, which the seed and
    the six live-data tools cannot answer, must drive a search_docs call over
    the built-in `herd-manual` corpus followed by a read_doc of a hit.

    This is the test that catches what the unit tests cannot: the manual
    missing from the ai-orchestrator image (the service has no dev mount, so a
    stale image is the likely failure), the source registry coming up empty in
    the container, and the tools never reaching the provider's tool list.

    One retry (issue #1270): when the first turn searched without error and
    then answered without reading the manual, the same question is asked once
    more and the second answer is judged by the same assertions. A second miss
    in a row fails. Any other shape fails on the first turn.
    """
    skip_on_ai_mock()
    if not ai_provider_configured():
        pytest.skip("AI provider not configured on this host; live docs lookup not exercised")

    reservation, _device = admin_reservation
    question = (
        "According to the HERD user manual, how does LDAP group sync decide "
        "which directory groups map into HERD groups? Search the documentation "
        "before answering and name the manual page you used."
    )

    async with httpx.AsyncClient(verify=False, timeout=180.0) as client:
        status_resp = await client.get(f"{base_url}/ai/status")
        if not status_resp.json().get("enabled"):
            pytest.skip("ai-orchestrator reports disabled; container env may not match runner env")

        async def ask() -> httpx.Response:
            return await client.post(
                f"{base_url}/ai/reservations/{reservation['id']}/assistant",
                json={"question": question},
                headers={"Authorization": f"Bearer {admin_token}"},
            )

        resp = await ask()
        retried = _searched_without_reading(resp)
        if retried:
            first_names = [c["name"] for c in resp.json()["tool_calls"]]
            print(
                "issue #1270 retry taken: the first turn searched the docs without "
                f"reading the manual (tool calls {first_names}); asking once more"
            )
            resp = await ask()

    attempt = (
        " (second attempt: the first turn searched without reading the manual and "
        "was retried once, issue #1270)"
        if retried
        else ""
    )
    assert resp.status_code == 200, f"expected 200, got {resp.status_code}: {resp.text}"
    body = resp.json()
    calls = body["tool_calls"]
    names = [c["name"] for c in calls]

    assert "search_docs" in names, (
        f"a HERD how-to question must reach the documentation tools; saw {names}. "
        "An empty source registry in the container (no /app/docs/manual) hides them."
    )
    first_search = names.index("search_docs")
    read_positions = [
        i
        for i, call in enumerate(calls)
        if call["name"] == "read_doc" and "herd-manual" in call["arguments_summary"]
    ]
    assert read_positions, (
        f"a search hit must be followed by a read of the manual page; saw {calls}{attempt}"
    )
    assert max(read_positions) > first_search, (
        f"read_doc must follow the search that found the page; order was {names}{attempt}"
    )
    assert not any(c["name"] in {"search_docs", "read_doc"} and c["error"] for c in calls), (
        f"documentation tool calls must not error: {calls}"
    )
    assert isinstance(body["answer"], str) and body["answer"].strip()


# --- The same loop on the AI mock: scripted tool calls, real tools (issue #1408) ---


async def _ask_on_the_mock(base_url, admin_token, reservation_id, question) -> dict:
    async with httpx.AsyncClient(verify=False, timeout=30.0) as client:
        resp = await client.post(
            f"{base_url}/ai/reservations/{reservation_id}/assistant",
            json={"question": question},
            headers={"Authorization": f"Bearer {admin_token}"},
        )
    assert resp.status_code == 200, f"expected 200, got {resp.status_code}: {resp.text}"
    body = resp.json()
    assert body["model"] == ai_mock_settings()["AI_MODEL"]
    assert body["stop_reason"] == "end_turn"
    assert body["input_tokens"] > 0 and body["output_tokens"] > 0
    return body


async def test_assistant_tool_loop_on_the_mock_reads_the_device(
    base_url, admin_token, admin_reservation
):
    """One scripted get_device call: dispatched to the real inventory, and its result
    carried back, since the mock answers with the name it finds in that result."""
    require_ai_mock()
    reservation, device = admin_reservation

    body = await _ask_on_the_mock(
        base_url, admin_token, reservation["id"], f"herd-ai-mock:read {device['id']}"
    )

    assert [(c["name"], c["error"]) for c in body["tool_calls"]] == [("get_device", None)]
    assert body["tool_iterations"] == 2
    assert body["answer"] == f"herd-ai-mock answer: the device is named {device['name']}"
    assert body["pending_apply"] is None
    assert body["conversation_id"]


async def test_assistant_write_flow_on_the_mock_runs_schema_propose_schedule(
    base_url, admin_token, admin_reservation
):
    """The write tools end to end: the schema tool's allowed_keys (from inventory) let
    the script propose a hostname, the proposal's version id (from inventory) is what
    the script schedules, and inventory's answer to that schedule comes back to the
    script.

    The answer is a refusal, on purpose and on every healthy stack: the fixture
    device's driver (conftest's `mgmt_driver`) is a Management driver, so it passes
    the configure-capability gate (herd_common.device_config
    CONFIGURE_CONNECTION_TYPES), and the reservation is ACTIVE, holds the device, and
    the caller is an admin, so it passes the reservation check (CFG-JOB-4); but its
    package carries no driver_metadata.json, so `supports_dry_run` is false and
    inventory refuses the dry run the tool always schedules with a fixed 422
    (services/inventory/app/routers/apply_jobs.py, `schedule_apply_job`). The tool
    surfaces that detail as its error, the script answers that the dry run could not
    be scheduled, and no pending_apply is set. A schedule tool that never reached
    inventory, or reached it with a wrong id, answers another error and fails here.
    """
    require_ai_mock()
    if ai_mock_settings()["AI_WRITE_TOOLS_ENABLED"] != "true":
        pytest.fail("docker-compose.ai-mock.yml must enable the write tools for this test")
    reservation, device = admin_reservation

    body = await _ask_on_the_mock(
        base_url, admin_token, reservation["id"], f"herd-ai-mock:write {device['id']} demo-fw-1"
    )

    calls = body["tool_calls"]
    assert [c["name"] for c in calls] == [
        "get_device_config_schema",
        "propose_config_change",
        "schedule_config_apply",
    ], body
    assert calls[0]["error"] is None and calls[1]["error"] is None, calls
    assert calls[2]["error"] == DRY_RUN_UNSUPPORTED_DETAIL, calls
    assert body["tool_iterations"] == 4
    assert body["answer"] == "herd-ai-mock answer: the dry run could not be scheduled"
    assert body["pending_apply"] is None, "pending_apply set though the schedule was refused"


async def test_assistant_docs_lookup_on_the_mock_reads_the_manual(
    base_url, admin_token, admin_reservation
):
    """search_docs then read_doc of the first hit, against the manual the image
    carries: an empty source registry in the container would answer no hit, a missing
    page an error, and the answer names the title read_doc returned."""
    require_ai_mock()
    reservation, _device = admin_reservation

    body = await _ask_on_the_mock(
        base_url, admin_token, reservation["id"], "herd-ai-mock:docs ldap group sync"
    )

    calls = body["tool_calls"]
    assert [(c["name"], c["error"]) for c in calls] == [
        ("search_docs", None),
        ("read_doc", None),
    ], calls
    assert "herd-manual" in calls[1]["arguments_summary"], calls
    prefix = "herd-ai-mock answer: according to the manual page "
    assert body["answer"].startswith(prefix), body["answer"]
    assert body["answer"] != prefix + "None"


async def test_assistant_refuses_a_tool_call_nested_too_deep_on_the_mock(
    base_url, admin_token, admin_reservation
):
    """Issue #1914 (AI-TOOL-14): a get_device call nested 5000 levels deep is refused
    before it reaches inventory, the script answers with the refusal it read, the turn
    is stored (the route answers 200, not 500), and the stored turn replays: the next
    turn of the same conversation reads the device."""
    require_ai_mock()
    reservation, device = admin_reservation
    refusal = (
        "an argument of get_device is nested deeper than 63 levels; "
        "call it again with a flatter value"
    )

    body = await _ask_on_the_mock(
        base_url, admin_token, reservation["id"], f"herd-ai-mock:deep 5000 {device['id']}"
    )

    calls = [(c["name"], c["arguments_summary"], c["error"]) for c in body["tool_calls"]]
    assert calls == [("get_device", "", refusal)], body
    assert body["tool_iterations"] == 2
    assert body["answer"] == f"herd-ai-mock answer: get_device refused the call: {refusal}"

    async with httpx.AsyncClient(verify=False, timeout=30.0) as client:
        resp = await client.post(
            f"{base_url}/ai/reservations/{reservation['id']}/assistant",
            json={
                "question": f"herd-ai-mock:read {device['id']}",
                "conversation_id": body["conversation_id"],
            },
            headers={"Authorization": f"Bearer {admin_token}"},
        )
    assert resp.status_code == 200, f"expected 200, got {resp.status_code}: {resp.text}"
    follow_up = resp.json()
    assert follow_up["conversation_id"] == body["conversation_id"]
    assert [(c["name"], c["error"]) for c in follow_up["tool_calls"]] == [("get_device", None)]
    assert follow_up["answer"] == f"herd-ai-mock answer: the device is named {device['name']}"


async def _turn_on_the_mock(base_url, admin_token, reservation_id, path, body) -> dict:
    """One assistant turn through the gateway, buffered (`assistant`) or streamed
    (`assistant/stream`, the body of its closing `done` frame), asserted 200."""
    async with httpx.AsyncClient(verify=False, timeout=30.0) as client:
        resp = await client.post(
            f"{base_url}/ai/reservations/{reservation_id}/{path}",
            json=body,
            headers={"Authorization": f"Bearer {admin_token}"},
        )
    assert resp.status_code == 200, f"expected 200, got {resp.status_code}: {resp.text}"
    if path == "assistant":
        return resp.json()
    event, data = resp.text.strip().split("\n\n")[-1].splitlines()
    assert event == "event: done", resp.text
    return json.loads(data.removeprefix("data: "))


@pytest.mark.parametrize("path", ["assistant", "assistant/stream"])
async def test_a_reply_ending_the_turn_with_a_call_replays_on_the_mock(
    base_url, admin_token, admin_reservation, path
):
    """Issue #1929 (AI-LOOP-9): the end-with-call script answers with text and a
    get_device call under the stop reason that ends a turn. The loop dispatches no
    call, stores the reply without it, and the next turn of the same conversation
    replays that history to the mock, which refuses a history holding a call without
    its result (the provider's 400), so a stored call would fail that turn with 502
    `Assistant call failed`. The next turn reads the device, so a tool round on top of
    the replayed history pairs too."""
    require_ai_mock()
    mock = ai_mock_module()
    reservation, device = admin_reservation

    first = await _turn_on_the_mock(
        base_url,
        admin_token,
        reservation["id"],
        path,
        {"question": f"herd-ai-mock:end-with-call {device['id']}"},
    )

    assert first["answer"] == mock.END_WITH_CALL_ANSWER, first
    assert first["tool_calls"] == []
    assert first["tool_iterations"] == 1
    assert first["stop_reason"] == "end_turn"
    assert first["model"] == ai_mock_settings()["AI_MODEL"]
    assert first["conversation_id"]

    follow_up = await _ask_on_the_mock_in(
        base_url,
        admin_token,
        reservation["id"],
        f"herd-ai-mock:read {device['id']}",
        first["conversation_id"],
    )

    assert follow_up["conversation_id"] == first["conversation_id"]
    assert [(c["name"], c["error"]) for c in follow_up["tool_calls"]] == [("get_device", None)]
    assert follow_up["tool_iterations"] == 2
    assert follow_up["answer"] == f"herd-ai-mock answer: the device is named {device['name']}"


async def _ask_on_the_mock_in(base_url, admin_token, reservation_id, question, conversation_id):
    """`_ask_on_the_mock` for a later turn of an existing conversation."""
    async with httpx.AsyncClient(verify=False, timeout=30.0) as client:
        resp = await client.post(
            f"{base_url}/ai/reservations/{reservation_id}/assistant",
            json={"question": question, "conversation_id": conversation_id},
            headers={"Authorization": f"Bearer {admin_token}"},
        )
    assert resp.status_code == 200, f"expected 200, got {resp.status_code}: {resp.text}"
    body = resp.json()
    assert body["stop_reason"] == "end_turn"
    return body


def _stored_texts(conversation_id: str) -> list[str]:
    """The conversation's messages in order, each as its role and its first text."""
    read = _psql(
        "SELECT role || ': ' || coalesce(content_blocks -> 0 ->> 'text', "
        "content_blocks -> 0 ->> 'type') FROM ai_orchestrator.assistant_messages "
        f"WHERE conversation_id = '{uuid.UUID(conversation_id)}' ORDER BY position",
        tuples_only=True,
    )
    assert read.returncode == 0, read.stderr
    return read.stdout.splitlines()


async def test_turns_whose_reader_leaves_on_the_mock_are_stored_whole(
    base_url, admin_token, admin_reservation
):
    """Issue #2471 (AI-STREAM-8) through the gateway and the real server: each streamed
    question is left at its first frame, and the connection closed; every turn still runs
    its tool and is stored with its answer, after the one before it."""
    require_ai_mock()
    reservation, device = admin_reservation
    first = await _ask_on_the_mock(base_url, admin_token, reservation["id"], "hello")
    conversation = first["conversation_id"]
    question = f"herd-ai-mock:read {device['id']}"

    async with httpx.AsyncClient(verify=False, timeout=30.0) as client:
        for turns in range(1, 4):
            async with client.stream(
                "POST",
                f"{base_url}/ai/reservations/{reservation['id']}/assistant/stream",
                json={"question": question, "conversation_id": conversation},
                headers={"Authorization": f"Bearer {admin_token}"},
            ) as resp:
                assert resp.status_code == 200
                assert await anext(resp.aiter_lines()) == "event: status"
            # Until then the next question is refused (AI-CONV-14).
            async with asyncio.timeout(20):
                while _stored_texts(conversation).count(f"USER: {question}") < turns:
                    await asyncio.sleep(0.5)

    turn = [
        f"USER: {question}",
        "ASSISTANT: tool_use",
        "TOOL: tool_result",
        f"ASSISTANT: herd-ai-mock answer: the device is named {device['name']}",
    ]
    assert _stored_texts(conversation)[-12:] == turn * 3


def _assistant_sessions_in_a_transaction() -> list[str]:
    """The state and last statement of each database session that left a transaction open
    over the assistant's tables."""
    read = _psql(
        "SELECT state || ': ' || left(query, 80) FROM pg_stat_activity "
        "WHERE state LIKE 'idle in transaction%' AND query LIKE '%ai_orchestrator.assistant_%'",
        tuples_only=True,
    )
    assert read.returncode == 0, read.stderr
    return read.stdout.splitlines()


@pytest.mark.parametrize("path", ["assistant", "assistant/stream"])
async def test_a_turn_that_waits_on_the_mock_holds_its_conversation_and_no_connection(
    base_url, admin_token, admin_reservation, path
):
    """Issue #2557 (AI-POOL-1, AI-CONV-14) on the real server and database: while the
    model takes its time, no session is in a transaction, the next question of the
    conversation is refused, and the one after the answer continues it."""
    require_ai_mock()
    reservation, _device = admin_reservation
    first = await _ask_on_the_mock(base_url, admin_token, reservation["id"], "hello")
    conversation = first["conversation_id"]

    slow = {"question": "herd-ai-mock:slow 5", "conversation_id": conversation}
    turn = asyncio.create_task(
        _turn_on_the_mock(base_url, admin_token, reservation["id"], path, slow)
    )
    await asyncio.sleep(1.5)
    assert _assistant_sessions_in_a_transaction() == []
    async with httpx.AsyncClient(verify=False, timeout=30.0) as client:
        refused = await client.post(
            f"{base_url}/ai/reservations/{reservation['id']}/assistant",
            json={"question": "hello?", "conversation_id": conversation},
            headers={"Authorization": f"Bearer {admin_token}"},
        )
    assert not turn.done(), "the slow answer came before the second question was sent"
    assert refused.status_code == 429, refused.text
    assert refused.json()["detail"]["error"] == "conversation_busy"
    assert (await turn)["answer"] == "herd-ai-mock answer: this answer took its time"

    await _ask_on_the_mock_in(base_url, admin_token, reservation["id"], "and now", conversation)
    asked = [text for text in _stored_texts(conversation) if text.startswith("USER: ")]
    assert asked[1:] == [f"USER: {slow['question']}", "USER: and now"]


async def test_assistant_without_a_directive_on_the_mock_gets_the_default_answer(
    base_url, admin_token, admin_reservation
):
    require_ai_mock()
    reservation, _device = admin_reservation

    body = await _ask_on_the_mock(
        base_url, admin_token, reservation["id"], "What devices are in this reservation?"
    )

    assert body["tool_calls"] == []
    assert body["tool_iterations"] == 1
    assert body["answer"] == ai_mock_module().DEFAULT_ANSWER
