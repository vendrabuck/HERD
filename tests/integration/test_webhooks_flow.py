"""Live integration: outbound webhook delivery end to end (issue #33, phase 4).

Requires a running stack. An admin registers a webhook subscription via
/api/v1/webhooks, a reservation is created so a reservation.created event fires
on HERD_RESERVATIONS, and the integration service's NATS consumer delivers a
signed POST to the registered target. We assert the delivery ledger:

  - a reachable 2xx receiver yields exactly one `delivered` row for the test's
    own event (idempotent; scoped by event_id, since neighboring tests' events
    also deliver to the subscription, issue #295), and
  - an unreachable / non-2xx receiver exhausts retries into a `dead` row,
    proving a failing target does not block delivery to others or the stream.

The success receiver is the integration service's own echo sink
(http://integration:8000/webhooks/echo), reachable on the docker network; it
refuses a POST that came through the gateway, and its hit count is admin-only
(issue #1107, test_echo_sink_is_closed_through_the_gateway). The
service /health endpoints are GET-only and would 405 a webhook POST, so they are
not usable as a 2xx target.

Both in-network targets resolve to compose-network (private) addresses, so they
are registrable only because docker-compose.override.yml names `integration` and
`reservations` in WEBHOOK_ALLOWED_HOSTS; any other internal host is refused with
422 (test_webhook_target_must_be_public).
"""

import asyncio
import hashlib
import hmac
import json
import os
import socket
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import nats
import pytest
from _nats_helpers import _nats_host_port, fetch_reservation_event
from conftest import _psql

pytestmark = pytest.mark.asyncio

# In-network targets (resolved by the integration container, not the host).
ECHO_TARGET = "http://integration:8000/webhooks/echo"
DEAD_TARGET = "http://reservations:8000/this-route-404s"

POLL_TIMEOUT_SECONDS = 60.0
POLL_INTERVAL_SECONDS = 1.0

# Issue #831: the health subscription's stream/subject, mirroring
# services/execution/app/services/health_scheduler.py's HEALTH_NATS_SUBJECT.
HEALTH_STREAM = "HERD_HEALTH"
HEALTH_NATS_SUBJECT = "herd.health.status_changed"
# herd_common is not on the integration test environment's import path (no
# tests/integration file imports it), so these mirror
# herd_common.outbox.NATS_MSG_ID_HEADER and herd_common.outbox.EVENT_ID_FIELD
# rather than importing them (same approach as test_health_alerting_flow.py).
_NATS_MSG_ID_HEADER = "Nats-Msg-Id"
_EVENT_ID_FIELD = "event_id"


NATS_URL_HOST = os.getenv("NATS_URL_HOST", "nats://localhost:4222")


def _nats_reachable() -> bool:
    """The stack publishes NATS to the host (NATS_URL_HOST); use it as a 'stack
    is up' probe."""
    try:
        with socket.create_connection(_nats_host_port(NATS_URL_HOST), timeout=2.0):
            return True
    except OSError:
        return False


if not _nats_reachable():
    pytest.skip(f"NATS not reachable at {NATS_URL_HOST}; stack not up", allow_module_level=True)


def _reservation_body(device_id: str, purpose_category: str | None = None) -> dict:
    now = datetime.now(timezone.utc)
    body = {
        "device_ids": [device_id],
        "purpose": "webhook delivery integration test",
        "start_time": now.isoformat(),
        "end_time": (now + timedelta(hours=1)).isoformat(),
    }
    if purpose_category is not None:
        body["purpose_category"] = purpose_category
    return body


async def _register_webhook(
    admin_client, target_url: str, event_types: list[str] | None = None
) -> dict:
    resp = await admin_client.post(
        "/v1/webhooks",
        json={
            "target_url": target_url,
            "event_types": event_types or ["reservation.created"],
            "description": "integration webhook test",
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _health_transition_payload(device_id: str) -> dict:
    """Mirrors the payload shape execution's health scheduler stages (see
    services/execution/app/services/health_scheduler.py and
    tests/integration/test_health_alerting_flow.py's _event_payload)."""
    return {
        "event": "device.health_transition",
        "event_id": str(uuid.uuid4()),
        "device_id": device_id,
        "device_name": f"webhook-health-test-{device_id[:8]}",
        "old_status": "HEALTHY",
        "new_status": "UNREACHABLE",
        "transition_kind": "bad_news",
        "consecutive_failures": 3,
        "last_run_id": str(uuid.uuid4()),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


async def _publish_health_event(payload: dict) -> None:
    """Publish straight to HERD_HEALTH / herd.health.status_changed, bypassing
    the outbox producer (execution's health scheduler). The caller must have
    stamped payload["event_id"]; this sets the matching Nats-Msg-Id header so
    the outbox relay's contract is mirrored exactly (issue #611): without it
    the consumer's dedupe key falls back to `<stream>:<sequence>`, and a
    container-recreated NATS (no volume) resets sequences while Postgres keeps
    prior rows under those same keys, so a rerun's insert would be swallowed
    as a redelivery. Same pattern as test_health_alerting_flow.py's
    _publish_health_event and test_failed_teardown.py's _publish_event.
    """
    nats_url = os.getenv("NATS_URL_HOST", "nats://localhost:4222")
    nc = await nats.connect(nats_url, connect_timeout=5)
    try:
        js = nc.jetstream()
        # Confirm the stream exists rather than re-declaring it: the stream is
        # created by execution's lifespan, and add_stream against an existing
        # stream with a different config (e.g. a configured max_age, issue
        # #620) raises instead of returning it.
        await js.stream_info(HEALTH_STREAM)
        await js.publish(
            HEALTH_NATS_SUBJECT,
            json.dumps(payload).encode(),
            headers={_NATS_MSG_ID_HEADER: payload[_EVENT_ID_FIELD]},
        )
    finally:
        await nc.close()


async def _poll_for_status(
    admin_client, webhook_id: str, statuses: set[str], event_id: str | None = None
) -> list[dict]:
    """Poll the delivery ledger until a row with one of `statuses` appears.

    When `event_id` is given, only rows for that event are considered (and
    returned): tests run against a shared stack, so a neighboring test's
    in-flight reservation event also delivers to this subscription, and an
    unscoped poll can be satisfied by that leaked row (issue #295).
    """
    deadline = asyncio.get_event_loop().time() + POLL_TIMEOUT_SECONDS
    while asyncio.get_event_loop().time() < deadline:
        resp = await admin_client.get(f"/v1/webhooks/{webhook_id}/deliveries")
        assert resp.status_code == 200, resp.text
        rows = resp.json()
        if event_id is not None:
            rows = [r for r in rows if r["event_id"] == event_id]
        if any(r["status"] in statuses for r in rows):
            return rows
        await asyncio.sleep(POLL_INTERVAL_SECONDS)
    return []


async def test_webhook_delivered_exactly_once(admin_client, fresh_device):
    """A reachable 2xx receiver gets exactly one `delivered` ledger row."""
    webhook = await _register_webhook(admin_client, ECHO_TARGET)
    webhook_id = webhook["id"]
    # The secret is returned once at creation so a receiver can verify signatures.
    assert webhook["secret"]

    reservation_id = None
    try:
        create = await admin_client.post(
            "/v1/reservations",
            json=_reservation_body(fresh_device["id"], purpose_category="qa_regression"),
        )
        assert create.status_code == 201, create.text
        reservation_id = create.json()["id"]
        # purpose_category (issue #646 phase 1) round-trips through the v1
        # facade create response.
        assert create.json()["purpose_category"] == "qa_regression"

        # Scope the assertion to THIS test's event. Other tests create
        # reservations against the same stack, and a neighboring
        # reservation.created event still in flight when this subscription is
        # registered is also (correctly) delivered to it, so counting all
        # delivered rows on the subscription is racy (issue #295). Read our
        # reservation's event off HERD_RESERVATIONS (matched on the unique
        # reservation_id) and pin the ledger checks to its producer-stamped
        # event_id, which is exactly the ledger row's idempotency key.
        raw_event = await fetch_reservation_event(
            reservation_id, "reservation.created", timeout=POLL_TIMEOUT_SECONDS
        )
        assert raw_event is not None, "reservation.created never appeared on the stream"
        raw_event_body = json.loads(raw_event)
        expected_event_id = raw_event_body["event_id"]
        # The outbox payload itself carries purpose_category (issue #646
        # phase 1), additive on every reservation.* lifecycle event.
        assert raw_event_body["purpose_category"] == "qa_regression"

        rows = await _poll_for_status(
            admin_client, webhook_id, {"delivered"}, event_id=expected_event_id
        )
        delivered = [r for r in rows if r["status"] == "delivered"]
        assert delivered, f"no delivered row for event {expected_event_id}; ledger={rows}"
        # Idempotent: a redelivered event must not double-send. Exactly one
        # delivered row for this event_id; do not weaken this to >= 1.
        assert len(delivered) == 1, f"expected exactly one delivered row, got {delivered}"
        assert delivered[0]["event_type"] == "reservation.created"
        assert delivered[0]["response_status"] == 200
    finally:
        if reservation_id:
            await admin_client.delete(f"/v1/reservations/{reservation_id}")
        await admin_client.delete(f"/v1/webhooks/{webhook_id}")


async def test_webhook_failure_dead_letters(admin_client, fresh_device):
    """An unreachable / non-2xx receiver exhausts retries into a `dead` row,
    proving a failing target does not block the consumer or other deliveries."""
    webhook = await _register_webhook(admin_client, DEAD_TARGET)
    webhook_id = webhook["id"]

    reservation_id = None
    try:
        create = await admin_client.post(
            "/v1/reservations", json=_reservation_body(fresh_device["id"])
        )
        assert create.status_code == 201, create.text
        reservation_id = create.json()["id"]

        rows = await _poll_for_status(admin_client, webhook_id, {"dead", "failed"})
        terminal = [r for r in rows if r["status"] in ("dead", "failed")]
        assert terminal, f"no dead-letter row appeared; ledger={rows}"
        assert terminal[0]["status"] == "dead"
        assert terminal[0]["attempts"] >= 1
        # The ledger carries the answer's status only, never httpx's text.
        # The dead target answers a POST with a 4xx (405 today, since the route only
        # serves GET); the ledger text names whatever status the receiver answered.
        assert terminal[0]["response_status"] is not None
        assert terminal[0]["last_error"] == (
            f"upstream answered HTTP {terminal[0]['response_status']}"
        )
    finally:
        if reservation_id:
            await admin_client.delete(f"/v1/reservations/{reservation_id}")
        await admin_client.delete(f"/v1/webhooks/{webhook_id}")


async def test_webhook_target_must_be_public(admin_client):
    """A destination whose host resolves to a non-public address (here the
    stack's own Postgres, on the compose network) and is not named in
    WEBHOOK_ALLOWED_HOSTS is refused at registration, and nothing is stored."""
    target = "http://postgres:5432/hook"
    resp = await admin_client.post(
        "/v1/webhooks",
        json={"target_url": target, "event_types": ["reservation.created"]},
    )
    assert resp.status_code == 422, resp.text
    assert resp.json() == {"detail": "target_url must resolve to a public address"}
    listed = await admin_client.get("/v1/webhooks")
    assert listed.status_code == 200, listed.text
    assert target not in [w["target_url"] for w in listed.json()]


async def test_unknown_event_type_rejected(admin_client):
    """The registration validator rejects an event type outside the known set.

    The target is the allowlisted echo sink, so the event type is the ONLY thing
    wrong with the request (issue #1147: example.invalid is itself refused with 422
    since #1105, so a bare status check could not tell the two refusals apart)."""
    resp = await admin_client.post(
        "/v1/webhooks",
        json={"target_url": ECHO_TARGET, "event_types": ["reservation.boom"]},
    )
    assert resp.status_code == 422, resp.text
    errors = resp.json()["detail"]
    assert [e["loc"][-1] for e in errors] == ["event_types"], errors
    assert "unknown event_types ['reservation.boom']" in errors[0]["msg"], errors


async def test_webhooks_require_admin(user_client):
    """A non-admin cannot register a webhook."""
    resp = await user_client.post(
        "/v1/webhooks",
        json={"target_url": "https://example.invalid/hook", "event_types": ["reservation.created"]},
    )
    assert resp.status_code == 403, resp.text


async def test_device_health_transition_event_type_accepted(admin_client):
    """Issue #831: the registration validator now accepts
    device.health_transition alongside the six reservation lifecycle events.
    The target is the allowlisted echo sink: a registered destination must
    resolve, so a placeholder such as example.invalid is refused."""
    resp = await admin_client.post(
        "/v1/webhooks",
        json={
            "target_url": ECHO_TARGET,
            "event_types": ["device.health_transition"],
        },
    )
    assert resp.status_code == 201, resp.text
    webhook_id = resp.json()["id"]
    await admin_client.delete(f"/v1/webhooks/{webhook_id}")


async def test_webhook_delivered_for_health_transition(admin_client, fresh_device):
    """Issue #831: a subscription for device.health_transition receives a
    signed delivery when a health event is published on HERD_HEALTH, proving
    the integration service's second durable consumer (herd.health.*) is
    wired end to end, independently of the reservations consumer.

    The event is published directly to HERD_HEALTH rather than driven through
    the real health-polling scheduler (which needs minutes against a live
    driver to fail a device N times); the producer side is exhaustively
    covered by execution's own unit tests. This proves the integration
    service's consumer + delivery path, matching
    test_health_alerting_flow.py's approach for the notifications consumer.
    """
    webhook = await _register_webhook(
        admin_client, ECHO_TARGET, event_types=["device.health_transition"]
    )
    webhook_id = webhook["id"]
    assert webhook["secret"]

    payload = _health_transition_payload(fresh_device["id"])
    try:
        await _publish_health_event(payload)

        rows = await _poll_for_status(
            admin_client, webhook_id, {"delivered"}, event_id=payload["event_id"]
        )
        delivered = [r for r in rows if r["status"] == "delivered"]
        assert delivered, f"no delivered row for event {payload['event_id']}; ledger={rows}"
        # Idempotent, same as the reservation.created case: exactly one
        # delivered row for this event_id.
        assert len(delivered) == 1, f"expected exactly one delivered row, got {delivered}"
        assert delivered[0]["event_type"] == "device.health_transition"
        assert delivered[0]["response_status"] == 200
    finally:
        await admin_client.delete(f"/v1/webhooks/{webhook_id}")


async def test_paused_webhook_receives_nothing_until_resumed(admin_client, fresh_device):
    """Issue #1078: PATCH {"is_active": false} pauses a subscription without deleting
    it or its ledger; an event handled while it is paused gives it no row (a still
    active control subscription proves the event was handled), and nothing is
    replayed on resume, while the next event reaches it again."""
    paused = await _register_webhook(
        admin_client, ECHO_TARGET, event_types=["device.health_transition"]
    )
    control = await _register_webhook(
        admin_client, ECHO_TARGET, event_types=["device.health_transition"]
    )
    try:
        resp = await admin_client.patch(f"/v1/webhooks/{paused['id']}", json={"is_active": False})
        assert resp.status_code == 200, resp.text
        assert resp.json()["is_active"] is False
        assert "secret" not in resp.json()

        refused = await admin_client.patch(
            f"/v1/webhooks/{paused['id']}",
            json={"is_active": True, "target_url": ECHO_TARGET},
        )
        assert refused.status_code == 422, refused.text

        missed = _health_transition_payload(fresh_device["id"])
        await _publish_health_event(missed)
        control_rows = await _poll_for_status(
            admin_client, control["id"], {"delivered"}, event_id=missed["event_id"]
        )
        assert control_rows, "the control subscription never received the event"
        ledger = await admin_client.get(f"/v1/webhooks/{paused['id']}/deliveries")
        assert ledger.status_code == 200, ledger.text
        assert [r for r in ledger.json() if r["event_id"] == missed["event_id"]] == []

        resumed = await admin_client.patch(f"/v1/webhooks/{paused['id']}", json={"is_active": True})
        assert resumed.status_code == 200, resumed.text
        assert resumed.json()["is_active"] is True

        after = _health_transition_payload(fresh_device["id"])
        await _publish_health_event(after)
        rows = await _poll_for_status(
            admin_client, paused["id"], {"delivered"}, event_id=after["event_id"]
        )
        assert [r["status"] for r in rows] == ["delivered"], rows
        ledger = await admin_client.get(f"/v1/webhooks/{paused['id']}/deliveries")
        assert [r for r in ledger.json() if r["event_id"] == missed["event_id"]] == []
    finally:
        await admin_client.delete(f"/v1/webhooks/{paused['id']}")
        await admin_client.delete(f"/v1/webhooks/{control['id']}")


async def test_a_delete_that_did_not_finish_receives_nothing_and_a_second_delete_finishes(
    admin_client, fresh_device
):
    """Issue #1771 (INTEG-HOOK-25, INTEG-HOOK-9, INTEG-HOOK-11), against the real
    secrets service and Postgres. A delete whose answer was lost after the secrets
    service removed the key leaves the row with `delete_started_at` set and the key
    gone; that state is made here directly (the column set and the secret's row
    removed through psql), since no seam delays the secrets service's answer. The
    subscription then shows `delete_pending`, refuses a resume with 409, and is not
    delivered to; a second delete answers 204, and the subscription and its ledger
    are gone.

    The wait is positive. The integration service's health durable fetches one
    message at a time and handles it to the end before the next fetch, and
    handle_event returns only after every target's delivery has returned, which a
    delivery does after it records its row. So once a control subscription holds a
    row for a sentinel event published after the event under test, the fan-out of
    that event has finished for every target it loaded: a row for the marked
    subscription would already be there."""
    pending = await _register_webhook(
        admin_client, ECHO_TARGET, event_types=["device.health_transition"]
    )
    control = await _register_webhook(
        admin_client, ECHO_TARGET, event_types=["device.health_transition"]
    )
    finished = False
    try:
        key_id = _psql(
            "SELECT signing_key_id FROM integration.webhook_subscriptions "
            f"WHERE id = '{pending['id']}'",
            tuples_only=True,
        )
        assert key_id.returncode == 0, key_id.stderr
        key_id = str(uuid.UUID(key_id.stdout.strip()))
        marked = _psql(
            "UPDATE integration.webhook_subscriptions SET delete_started_at = now() "
            f"WHERE id = '{pending['id']}'"
        )
        assert marked.returncode == 0, marked.stderr
        removed = _psql(f"DELETE FROM secrets.secrets WHERE id = '{key_id}'")
        assert removed.returncode == 0, removed.stderr

        row = await admin_client.get(f"/v1/webhooks/{pending['id']}")
        assert row.status_code == 200, row.text
        assert (row.json()["is_active"], row.json()["delete_pending"]) == (True, True)
        refused = await admin_client.patch(
            f"/v1/webhooks/{pending['id']}", json={"is_active": True}
        )
        assert refused.status_code == 409, refused.text
        assert refused.json() == {
            "detail": "A delete of this subscription has not finished, so its signing key "
            "may be gone; delete it again"
        }

        event = _health_transition_payload(fresh_device["id"])
        await _publish_health_event(event)
        control_rows = await _poll_for_status(
            admin_client, control["id"], {"delivered"}, event_id=event["event_id"]
        )
        assert control_rows, "the control subscription never received the event"
        sentinel = _health_transition_payload(fresh_device["id"])
        await _publish_health_event(sentinel)
        sentinel_rows = await _poll_for_status(
            admin_client, control["id"], {"delivered"}, event_id=sentinel["event_id"]
        )
        assert sentinel_rows, "the control subscription never received the sentinel event"
        ledger = await admin_client.get(f"/v1/webhooks/{pending['id']}/deliveries")
        assert ledger.status_code == 200, ledger.text
        assert [
            r for r in ledger.json() if r["event_id"] in {event["event_id"], sentinel["event_id"]}
        ] == []

        gone = await admin_client.delete(f"/v1/webhooks/{pending['id']}")
        assert gone.status_code == 204, gone.text
        finished = True
        after = await admin_client.get(f"/v1/webhooks/{pending['id']}")
        assert after.status_code == 404, after.text
        assert after.json() == {"detail": "Webhook not found"}
    finally:
        if not finished:
            await admin_client.delete(f"/v1/webhooks/{pending['id']}")
        await admin_client.delete(f"/v1/webhooks/{control['id']}")


async def test_echo_sink_is_closed_through_the_gateway(admin_client, user_client, base_url):
    """Issue #1107: the test sink adds no unauthenticated route to the gateway.

    A POST through Traefik is refused even with an admin token (the gateway's
    forwarding headers mark it), and the hit count needs an admin token. The
    in-network POST from integration's delivery worker is covered by the
    delivered-row tests above, which use the same sink as their target.
    """
    event_id = f"gw-probe-{uuid.uuid4()}"
    body = json.dumps({"event_id": event_id})
    posted = await admin_client.post(
        "/v1/webhooks/echo", content=body, headers={"Content-Type": "application/json"}
    )
    assert posted.status_code == 403, posted.text
    assert posted.json() == {
        "detail": "The test sink accepts deliveries from inside the stack network only"
    }

    async with httpx.AsyncClient(base_url=base_url, verify=False, timeout=30.0) as anonymous:
        unauthenticated = await anonymous.get(
            "/v1/webhooks/echo/hits", params={"event_id": event_id}
        )
        assert unauthenticated.status_code in (401, 403), unauthenticated.text
        refused_post = await anonymous.post(
            "/v1/webhooks/echo", content=body, headers={"Content-Type": "application/json"}
        )
        assert refused_post.status_code == 403, refused_post.text

    as_user = await user_client.get("/v1/webhooks/echo/hits", params={"event_id": event_id})
    assert as_user.status_code == 403, as_user.text

    as_admin = await admin_client.get("/v1/webhooks/echo/hits", params={"event_id": event_id})
    assert as_admin.status_code == 200, as_admin.text
    # The refused POSTs were never counted.
    assert as_admin.json() == {"event_id": event_id, "count": 0, "signatures": []}


async def test_deleting_a_subscription_deletes_its_ledger_rows(admin_client):
    """INTEG-HOOK-8 (issue #1081): the ledger's foreign key is ON DELETE CASCADE.

    The SQLite unit backend does not enforce foreign keys by default, so this is
    the check against the real Postgres schema. A ledger row is written straight
    into integration.webhook_deliveries (no event needs to be delivered), then the
    subscription is deleted through the API and the row must be gone.
    """
    webhook = await _register_webhook(admin_client, ECHO_TARGET)
    webhook_id = webhook["id"]
    probe_event = f"cascade-probe-{uuid.uuid4()}"
    deleted = False
    try:
        inserted = _psql(
            "INSERT INTO integration.webhook_deliveries "
            "(id, subscription_id, event_id, event_type, status, attempts) VALUES "
            f"(gen_random_uuid(), '{webhook_id}', '{probe_event}', 'reservation.created', "
            "'dead', 1)"
        )
        assert inserted.returncode == 0, inserted.stderr
        ledger = await admin_client.get(f"/v1/webhooks/{webhook_id}/deliveries")
        assert [r["event_id"] for r in ledger.json()] == [probe_event]

        resp = await admin_client.delete(f"/v1/webhooks/{webhook_id}")
        assert resp.status_code == 204, resp.text
        deleted = True

        remaining = _psql(
            "SELECT count(*) FROM integration.webhook_deliveries "
            f"WHERE subscription_id = '{webhook_id}'",
            tuples_only=True,
        )
        assert remaining.returncode == 0, remaining.stderr
        assert remaining.stdout.strip() == "0"
    finally:
        if not deleted:
            await admin_client.delete(f"/v1/webhooks/{webhook_id}")


async def test_signing_key_lives_in_the_secrets_service(admin_client, fresh_device):
    """Issue #1106 (INTEG-HOOK-24, INTEG-HOOK-25, INTEG-HOOK-27): the signing key is a
    secret in the secrets service and the integration schema holds only its id.

    Registration with an explicit key stores it as `webhook-signing-key-<id>`, a
    secret the integration service manages (issue #1650, so the admin reveal is
    refused and the stored value is proven by the signature instead); no row of
    either integration table, read as text, contains the key; the echo sink
    received the event with `X-HERD-Signature` equal to the HMAC of the published
    bytes under that key (INTEG-SINK-3 records each distinct signature per event, so
    a neighboring subscription's delivery of the same event cannot satisfy the
    check); and the delete removes the secret as well as the subscription.
    """
    signing_key = f"it-1106-{uuid.uuid4().hex}"
    resp = await admin_client.post(
        "/v1/webhooks",
        json={
            "target_url": ECHO_TARGET,
            "event_types": ["device.health_transition"],
            "secret": signing_key,
        },
    )
    assert resp.status_code == 201, resp.text
    webhook_id = resp.json()["id"]
    assert resp.json()["secret"] == signing_key
    deleted = False
    try:
        key_id = _psql(
            "SELECT signing_key_id FROM integration.webhook_subscriptions "
            f"WHERE id = '{webhook_id}'",
            tuples_only=True,
        )
        assert key_id.returncode == 0, key_id.stderr
        key_id = str(uuid.UUID(key_id.stdout.strip()))

        stored = await admin_client.get(f"/secrets/secrets/{key_id}")
        assert stored.status_code == 200, stored.text
        assert stored.json()["name"] == f"webhook-signing-key-{webhook_id}"
        assert stored.json()["managed_by"] == "integration"

        payload = _health_transition_payload(fresh_device["id"])
        await _publish_health_event(payload)
        rows = await _poll_for_status(
            admin_client, webhook_id, {"delivered"}, event_id=payload["event_id"]
        )
        assert [r["status"] for r in rows] == ["delivered"], rows
        # _publish_health_event sends exactly json.dumps(payload).encode(), and the
        # delivery POSTs the consumed bytes unchanged (INTEG-HOOK-12). The HMAC is
        # computed here as herd_common.webhooks.sign_body does, since herd_common is
        # not importable from this suite.
        published = json.dumps(payload).encode()
        expected = "sha256=" + hmac.new(signing_key.encode(), published, hashlib.sha256).hexdigest()
        hits = await admin_client.get(
            "/v1/webhooks/echo/hits", params={"event_id": payload["event_id"]}
        )
        assert hits.status_code == 200, hits.text
        assert expected in hits.json()["signatures"], hits.json()

        for table in ("webhook_subscriptions", "webhook_deliveries"):
            leaked = _psql(
                f"SELECT count(*) FROM integration.{table} AS t "
                f"WHERE t::text LIKE '%{signing_key}%'",
                tuples_only=True,
            )
            assert leaked.returncode == 0, leaked.stderr
            assert leaked.stdout.strip() == "0", table
        columns = _psql(
            "SELECT count(*) FROM information_schema.columns WHERE table_schema = "
            "'integration' AND table_name = 'webhook_subscriptions' AND column_name = 'secret'",
            tuples_only=True,
        )
        assert columns.stdout.strip() == "0"

        gone = await admin_client.delete(f"/v1/webhooks/{webhook_id}")
        assert gone.status_code == 204, gone.text
        deleted = True
        after = await admin_client.get(f"/secrets/secrets/{key_id}")
        assert after.status_code == 404, after.text
    finally:
        if not deleted:
            await admin_client.delete(f"/v1/webhooks/{webhook_id}")


MANAGED_DETAIL = (
    "This secret is managed by the integration service; it can be changed or removed "
    "only through that service"
)


async def test_a_webhook_signing_key_is_managed_by_the_integration_service(admin_client):
    """Issue #1650 (OPS-SECRET-20 to OPS-SECRET-22, INV-HYP-17, INTEG-HOOK-24,
    INTEG-HOOK-25), through the gateway: a registered webhook's signing key is listed
    by the secrets service with `managed_by` `integration`; the admin reveal, replace,
    and delete each answer the fixed 409 and leave it in place; inventory refuses it
    as a hypervisor credential with 422 and registers nothing; and deleting the
    webhook (which no longer forwards the admin's token) removes the key."""
    resp = await admin_client.post(
        "/v1/webhooks",
        json={"target_url": ECHO_TARGET, "event_types": ["device.health_transition"]},
    )
    assert resp.status_code == 201, resp.text
    webhook_id = resp.json()["id"]
    deleted = False
    hypervisor_id = None
    try:
        key_id = _psql(
            "SELECT signing_key_id FROM integration.webhook_subscriptions "
            f"WHERE id = '{webhook_id}'",
            tuples_only=True,
        )
        assert key_id.returncode == 0, key_id.stderr
        key_id = str(uuid.UUID(key_id.stdout.strip()))

        listed = await admin_client.get("/secrets/secrets")
        assert listed.status_code == 200, listed.text
        [row] = [s for s in listed.json() if s["id"] == key_id]
        assert row["managed_by"] == "integration"

        refusals = (
            await admin_client.get(f"/secrets/secrets/{key_id}/value"),
            await admin_client.put(
                f"/secrets/secrets/{key_id}", json={"data": {"hmac_key": "replaced"}}
            ),
            await admin_client.delete(f"/secrets/secrets/{key_id}"),
        )
        for refused in refusals:
            assert refused.status_code == 409, refused.text
            assert refused.json() == {"detail": MANAGED_DETAIL}
        meta = await admin_client.get(f"/secrets/secrets/{key_id}")
        assert meta.status_code == 200, meta.text
        assert meta.json()["key_version"] == row["key_version"]
        assert meta.json()["updated_at"] == row["updated_at"]

        hv = await admin_client.post(
            "/inventory/hypervisors",
            json={
                "name": f"it-1650-hv-{uuid.uuid4().hex[:8]}",
                "endpoint": "https://it-1650.example.local:8006",
                "hypervisor_type": "proxmox",
                "secret_id": key_id,
            },
        )
        if hv.status_code == 201:
            hypervisor_id = hv.json()["id"]
        assert hv.status_code == 422, hv.text
        assert hv.json()["detail"] == (
            "Secret is managed by a service and cannot be used as a hypervisor credential"
        )

        gone = await admin_client.delete(f"/v1/webhooks/{webhook_id}")
        assert gone.status_code == 204, gone.text
        deleted = True
        after = await admin_client.get(f"/secrets/secrets/{key_id}")
        assert after.status_code == 404, after.text
    finally:
        if hypervisor_id is not None:
            await admin_client.delete(f"/inventory/hypervisors/{hypervisor_id}")
        if not deleted:
            await admin_client.delete(f"/v1/webhooks/{webhook_id}")


# The keys of a subscription as the Webhooks page reads it, a list row or the
# PATCH answer (`Webhook` in frontend/src/types/webhook.types.ts).
_PAGE_WEBHOOK_KEYS = {
    "id",
    "target_url",
    "event_types",
    "is_active",
    "description",
    "created_by",
    "created_at",
    "delete_pending",
}

# The keys of a ledger row as the page reads it (`WebhookDelivery` there).
_PAGE_DELIVERY_KEYS = {
    "id",
    "subscription_id",
    "event_id",
    "event_type",
    "status",
    "attempts",
    "response_status",
    "last_error",
    "created_at",
    "delivered_at",
}


async def test_the_webhooks_page_calls_answer_no_signing_key(admin_client):
    """Issue #1330 (INTEG-UI-6, INTEG-UI-8, INTEG-HOOK-28), through the gateway: the
    calls the Webhooks page makes, in its order (register, list, pause, resume, the
    ledger, delete), answer the shapes the page reads, and only the register answer
    carries the signing key; every other answer is read as text and holds no part of
    it. One call the page never makes is checked the same way: the single-item
    GET, which a script reads. The ledger's rows, if any (the subscription listens
    to `device.health_transition`, which a health poll elsewhere in the stack can
    fire while the test runs), belong to this subscription and have the fields the
    page reads. After the delete, the single-item GET and the ledger answer 404
    `Webhook not found`."""
    description = f"it-1330-page-{uuid.uuid4().hex[:8]}"
    resp = await admin_client.post(
        "/v1/webhooks",
        json={
            "target_url": ECHO_TARGET,
            "event_types": ["device.health_transition"],
            "description": description,
        },
    )
    assert resp.status_code == 201, resp.text
    created = resp.json()
    webhook_id = created["id"]
    key = created["secret"]
    assert set(created) == _PAGE_WEBHOOK_KEYS | {"secret"}
    deleted = False
    try:
        answers = []
        listed = await admin_client.get("/v1/webhooks")
        assert listed.status_code == 200, listed.text
        [row] = [w for w in listed.json() if w["id"] == webhook_id]
        assert set(row) == _PAGE_WEBHOOK_KEYS
        assert row["description"] == description
        assert row["is_active"] is True
        answers.append(listed)

        for is_active in (False, True):
            patched = await admin_client.patch(
                f"/v1/webhooks/{webhook_id}", json={"is_active": is_active}
            )
            assert patched.status_code == 200, patched.text
            assert set(patched.json()) == _PAGE_WEBHOOK_KEYS
            assert patched.json()["is_active"] is is_active
            answers.append(patched)

        ledger = await admin_client.get(
            f"/v1/webhooks/{webhook_id}/deliveries", params={"limit": 100}
        )
        assert ledger.status_code == 200, ledger.text
        assert isinstance(ledger.json(), list), ledger.text
        for delivery in ledger.json():
            assert set(delivery) == _PAGE_DELIVERY_KEYS
            assert delivery["subscription_id"] == webhook_id
            assert delivery["event_type"] == "device.health_transition"
        answers.append(ledger)

        single = await admin_client.get(f"/v1/webhooks/{webhook_id}")
        assert single.status_code == 200, single.text
        answers.append(single)

        holding = [a.request.url.path for a in answers if key in a.text]
        assert holding == [], "an answer other than the register answer carries the key"

        gone = await admin_client.delete(f"/v1/webhooks/{webhook_id}")
        assert gone.status_code == 204, gone.text
        deleted = True
        for path in (f"/v1/webhooks/{webhook_id}", f"/v1/webhooks/{webhook_id}/deliveries"):
            after = await admin_client.get(path)
            assert after.status_code == 404, after.text
            assert after.json() == {"detail": "Webhook not found"}
    finally:
        if not deleted:
            await admin_client.delete(f"/v1/webhooks/{webhook_id}")
