"""Unit tests for outbound webhook subscriptions and delivery (issue #33).

No real NATS and no real network: httpx is faked per test and the DB is an
in-memory SQLite engine (StaticPool so every session sees the same database).
"""

import hashlib
import hmac
import json
import uuid
from datetime import datetime, timezone

import httpx
import jwt
import pytest
from app.database import Base, get_db
from app.main import app
from app.models.webhook import WebhookDelivery, WebhookSubscription
from app.schemas.webhook import KNOWN_EVENT_TYPES
from app.services import delivery as delivery_mod
from app.services import signing_keys
from app.services.delivery import Target, deliver_one, load_matching_targets
from herd_common.webhooks import WEBHOOK_SIGNATURE_HEADER, sign_body
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

SECRET = "3fcbb4bf16b0e162be24d2eb59065316c1e84194669ebf9270203280b18e18f7"


@pytest.fixture
async def session_factory():
    """A shared in-memory SQLite session factory with the webhook tables created."""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


def _token(role: str = "admin") -> str:
    return jwt.encode({"sub": str(uuid.uuid4()), "role": role}, SECRET, algorithm="HS256")


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


class _FakeResponse:
    def __init__(self, status_code: int):
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError(
                "error", request=httpx.Request("POST", "http://x"), response=self
            )


def _install_fake_httpx(monkeypatch, *, status_code=None, raise_exc=None):
    """Replace httpx.AsyncClient in the delivery module with a fake. Returns a
    dict whose `calls` list records each POST so tests can assert send counts."""
    record = {"calls": []}

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, content=None, headers=None):
            record["calls"].append({"url": url, "content": content, "headers": headers})
            if raise_exc is not None:
                raise raise_exc
            return _FakeResponse(status_code)

    monkeypatch.setattr(delivery_mod.httpx, "AsyncClient", _FakeClient)
    return record


# --- signer ---------------------------------------------------------------


def test_sign_body_is_stable_and_verifiable():
    body = b'{"event":"reservation.created"}'
    secret = "shh"
    sig = sign_body(body, secret)
    assert sig.startswith("sha256=")
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    assert sig == f"sha256={expected}"
    # Deterministic.
    assert sign_body(body, secret) == sig
    # Sensitive to body and key.
    assert sign_body(b"other", secret) != sig
    assert sign_body(body, "different") != sig


# --- subscription matching ------------------------------------------------


async def test_load_matching_targets_filters_by_event_and_active(session_factory):
    async with session_factory() as s:
        s.add_all(
            [
                WebhookSubscription(
                    target_url="https://a.example/hook",
                    event_types=["reservation.created", "reservation.failed"],
                ),
                WebhookSubscription(
                    target_url="https://b.example/hook",
                    event_types=["reservation.completed"],
                ),
                WebhookSubscription(
                    target_url="https://c.example/hook",
                    event_types=["reservation.created"],
                    is_active=False,
                ),
            ]
        )
        await s.commit()

    created = await load_matching_targets(session_factory, "reservation.created")
    assert {t.target_url for t in created} == {"https://a.example/hook"}

    completed = await load_matching_targets(session_factory, "reservation.completed")
    assert {t.target_url for t in completed} == {"https://b.example/hook"}


async def test_load_matching_targets_leaves_out_a_subscription_whose_delete_began(
    session_factory,
):
    """Issue #1771: a row whose delete began and did not finish may have lost its
    key, so it is never a target, active or not; the same row unmarked is one."""
    async with session_factory() as s:
        s.add_all(
            [
                WebhookSubscription(
                    target_url="https://live.example/hook",
                    event_types=["reservation.created"],
                ),
                WebhookSubscription(
                    target_url="https://deleting.example/hook",
                    event_types=["reservation.created"],
                    delete_started_at=datetime.now(timezone.utc),
                ),
                WebhookSubscription(
                    target_url="https://deleting-paused.example/hook",
                    event_types=["reservation.created"],
                    is_active=False,
                    delete_started_at=datetime.now(timezone.utc),
                ),
            ]
        )
        await s.commit()

    targets = await load_matching_targets(session_factory, "reservation.created")
    assert [t.target_url for t in targets] == ["https://live.example/hook"]


# --- delivery -------------------------------------------------------------


SIGNING_KEY = "topsecret"


async def _make_target(session_factory, event_types) -> Target:
    # The key lives in the secrets service (issue #1106); `signing_keys.call_service`
    # is the conftest's in-memory FakeSecretsService for every test.
    subscription_id = uuid.uuid4()
    key_id = signing_keys.call_service.put(SIGNING_KEY, subscription_id)
    async with session_factory() as s:
        sub = WebhookSubscription(
            id=subscription_id,
            target_url="https://recv.example/hook",
            event_types=event_types,
            signing_key_id=key_id,
        )
        s.add(sub)
        await s.commit()
        return Target(id=sub.id, target_url=sub.target_url, signing_key_id=sub.signing_key_id)


async def _deliveries(session_factory, subscription_id):
    from sqlalchemy import select

    async with session_factory() as s:
        return (
            (
                await s.execute(
                    select(WebhookDelivery).where(
                        WebhookDelivery.subscription_id == subscription_id
                    )
                )
            )
            .scalars()
            .all()
        )


async def test_delivery_2xx_writes_delivered_row(session_factory, monkeypatch):
    record = _install_fake_httpx(monkeypatch, status_code=200)
    target = await _make_target(session_factory, ["reservation.created"])
    body = b'{"event":"reservation.created","event_id":"evt-1"}'

    result = await deliver_one(
        session_factory, target, body, "evt-1", "reservation.created", timeout=1.0, attempts=3
    )
    assert result == "delivered"
    rows = await _deliveries(session_factory, target.id)
    assert len(rows) == 1
    assert rows[0].status == "delivered"
    assert rows[0].response_status == 200
    assert rows[0].delivered_at is not None
    # The signed header matches the exact body bytes sent.
    assert len(record["calls"]) == 1
    sent = record["calls"][0]
    assert sent["headers"][WEBHOOK_SIGNATURE_HEADER] == sign_body(body, SIGNING_KEY)
    assert sent["content"] == body


async def test_delivery_persistent_failure_retries_then_dead(session_factory, monkeypatch):
    record = _install_fake_httpx(monkeypatch, status_code=500)
    target = await _make_target(session_factory, ["reservation.created"])
    body = b'{"event":"reservation.created","event_id":"evt-2"}'

    result = await deliver_one(
        session_factory, target, body, "evt-2", "reservation.created", timeout=1.0, attempts=2
    )
    assert result == "dead"
    assert len(record["calls"]) == 2  # retried up to `attempts`
    rows = await _deliveries(session_factory, target.id)
    assert len(rows) == 1
    assert rows[0].status == "dead"
    assert rows[0].attempts == 2
    assert rows[0].response_status == 500
    assert rows[0].last_error == "upstream answered HTTP 500"


async def test_delivery_connection_error_is_retried_then_dead(session_factory, monkeypatch):
    record = _install_fake_httpx(monkeypatch, raise_exc=httpx.ConnectError("refused"))
    target = await _make_target(session_factory, ["reservation.created"])
    body = b'{"event":"reservation.created","event_id":"evt-3"}'

    result = await deliver_one(
        session_factory, target, body, "evt-3", "reservation.created", timeout=1.0, attempts=2
    )
    assert result == "dead"
    assert len(record["calls"]) == 2
    rows = await _deliveries(session_factory, target.id)
    assert rows[0].status == "dead"
    assert rows[0].last_error == "delivery failed (ConnectError)"


async def test_redelivered_event_with_delivered_row_is_skipped(session_factory, monkeypatch):
    record = _install_fake_httpx(monkeypatch, status_code=200)
    target = await _make_target(session_factory, ["reservation.created"])
    # Pre-seed a delivered ledger row for this (subscription, event).
    async with session_factory() as s:
        s.add(
            WebhookDelivery(
                subscription_id=target.id,
                event_id="evt-dup",
                event_type="reservation.created",
                status="delivered",
                attempts=1,
                response_status=200,
            )
        )
        await s.commit()

    result = await deliver_one(
        session_factory,
        target,
        b"{}",
        "evt-dup",
        "reservation.created",
        timeout=1.0,
        attempts=3,
    )
    assert result == "skipped"
    assert record["calls"] == []  # no second POST
    rows = await _deliveries(session_factory, target.id)
    assert len(rows) == 1  # no duplicate ledger row


# --- CRUD -----------------------------------------------------------------


def _client(session_factory) -> AsyncClient:
    async def _override_get_db():
        async with session_factory() as s:
            yield s

    app.dependency_overrides[get_db] = _override_get_db
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.fixture(autouse=True)
def _clear_overrides():
    yield
    app.dependency_overrides.clear()


async def test_create_requires_admin(session_factory):
    async with _client(session_factory) as c:
        resp = await c.post(
            "/webhooks",
            json={"target_url": "https://x.example/h", "event_types": ["reservation.created"]},
            headers=_auth(_token(role="user")),
        )
    assert resp.status_code == 403


async def test_create_generates_secret_when_omitted(session_factory):
    async with _client(session_factory) as c:
        resp = await c.post(
            "/webhooks",
            json={"target_url": "https://x.example/h", "event_types": ["reservation.created"]},
            headers=_auth(_token()),
        )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["secret"]  # generated
    assert len(body["secret"]) >= 20


async def test_create_accepts_explicit_secret(session_factory):
    async with _client(session_factory) as c:
        resp = await c.post(
            "/webhooks",
            json={
                "target_url": "https://x.example/h",
                "event_types": ["reservation.created"],
                "secret": "password",
            },
            headers=_auth(_token()),
        )
    assert resp.status_code == 201
    assert resp.json()["secret"] == "password"


async def test_create_rejects_unknown_event_type(session_factory):
    async with _client(session_factory) as c:
        resp = await c.post(
            "/webhooks",
            json={"target_url": "https://x.example/h", "event_types": ["reservation.exploded"]},
            headers=_auth(_token()),
        )
    assert resp.status_code == 422


async def test_create_rejects_non_http_url(session_factory):
    async with _client(session_factory) as c:
        resp = await c.post(
            "/webhooks",
            json={"target_url": "ftp://x.example/h", "event_types": ["reservation.created"]},
            headers=_auth(_token()),
        )
    assert resp.status_code == 422


async def test_list_omits_secret_and_get_404(session_factory):
    async with _client(session_factory) as c:
        created = await c.post(
            "/webhooks",
            json={"target_url": "https://x.example/h", "event_types": ["reservation.created"]},
            headers=_auth(_token()),
        )
        wid = created.json()["id"]

        listed = await c.get("/webhooks", headers=_auth(_token()))
        assert listed.status_code == 200
        assert all("secret" not in item for item in listed.json())

        got = await c.get(f"/webhooks/{wid}", headers=_auth(_token()))
        assert got.status_code == 200
        assert "secret" not in got.json()

        missing = await c.get(f"/webhooks/{uuid.uuid4()}", headers=_auth(_token()))
        assert missing.status_code == 404


async def test_delete_returns_204(session_factory):
    async with _client(session_factory) as c:
        created = await c.post(
            "/webhooks",
            json={"target_url": "https://x.example/h", "event_types": ["reservation.created"]},
            headers=_auth(_token()),
        )
        wid = created.json()["id"]
        deleted = await c.delete(f"/webhooks/{wid}", headers=_auth(_token()))
        assert deleted.status_code == 204
        # An empty answer names no media type (INTEG-HOOK-7).
        assert (deleted.content, deleted.headers.get("content-type")) == (b"", None)
        again = await c.get(f"/webhooks/{wid}", headers=_auth(_token()))
        assert again.status_code == 404


async def test_deliveries_endpoint_lists_ledger(session_factory):
    async with _client(session_factory) as c:
        created = await c.post(
            "/webhooks",
            json={"target_url": "https://x.example/h", "event_types": ["reservation.created"]},
            headers=_auth(_token()),
        )
        wid = created.json()["id"]

    # Seed a ledger row directly.
    async with session_factory() as s:
        s.add(
            WebhookDelivery(
                subscription_id=uuid.UUID(wid),
                event_id="evt-x",
                event_type="reservation.created",
                status="delivered",
                attempts=1,
                response_status=200,
            )
        )
        await s.commit()

    async with _client(session_factory) as c:
        rows = await c.get(f"/webhooks/{wid}/deliveries", headers=_auth(_token()))
    assert rows.status_code == 200
    data = rows.json()
    assert len(data) == 1
    assert data[0]["status"] == "delivered"
    assert data[0]["event_id"] == "evt-x"


async def test_deliveries_endpoint_404_for_missing_webhook(session_factory):
    async with _client(session_factory) as c:
        resp = await c.get(f"/webhooks/{uuid.uuid4()}/deliveries", headers=_auth(_token()))
    assert resp.status_code == 404
    assert resp.json() == {"detail": "Webhook not found"}


async def test_deliveries_endpoint_clamps_limit(session_factory):
    """`limit = max(1, min(limit, 500))` must clamp rather than pass 0/negative
    straight to SQL's LIMIT (which for limit=0 would return zero rows, not the
    newest one)."""
    async with _client(session_factory) as c:
        created = await c.post(
            "/webhooks",
            json={"target_url": "https://x.example/h", "event_types": ["reservation.created"]},
            headers=_auth(_token()),
        )
        wid = created.json()["id"]

    async with session_factory() as s:
        for i in range(3):
            s.add(
                WebhookDelivery(
                    subscription_id=uuid.UUID(wid),
                    event_id=f"evt-{i}",
                    event_type="reservation.created",
                    status="delivered",
                    attempts=1,
                    response_status=200,
                )
            )
        await s.commit()

    async with _client(session_factory) as c:
        clamped = await c.get(f"/webhooks/{wid}/deliveries?limit=0", headers=_auth(_token()))
        assert clamped.status_code == 200
        assert len(clamped.json()) == 1

        huge = await c.get(f"/webhooks/{wid}/deliveries?limit=999999", headers=_auth(_token()))
        assert huge.status_code == 200
        assert len(huge.json()) == 3


def test_known_event_types_are_the_documented_seven():
    """Issue #831 added device.health_transition to the six reservation
    lifecycle events, documented in docs/EXTERNAL_API.md's Event types list."""
    assert KNOWN_EVENT_TYPES == {
        "reservation.created",
        "reservation.updated",
        "reservation.cancelled",
        "reservation.completed",
        "reservation.failed",
        "reservation.expiring_soon",
        "device.health_transition",
    }


def test_event_payload_round_trips_for_signing():
    """The body signed is the exact JSON bytes; a receiver recomputes over them."""
    payload = {"event": "reservation.created", "reservation_id": "r1", "event_id": "e1"}
    body = json.dumps(payload).encode()
    sig = sign_body(body, "k")
    assert hmac.compare_digest(sig, sign_body(body, "k"))


# --- pause and resume (issue #1078) ---------------------------------------


async def _register(c, **extra) -> dict:
    resp = await c.post(
        "/webhooks",
        json={
            "target_url": "https://x.example/h",
            "event_types": ["reservation.created"],
            **extra,
        },
        headers=_auth(_token()),
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def test_patch_pauses_and_resumes_a_subscription(session_factory):
    async with _client(session_factory) as c:
        created = await _register(c)
        assert created["is_active"] is True

        paused = await c.patch(
            f"/webhooks/{created['id']}", json={"is_active": False}, headers=_auth(_token())
        )
        assert paused.status_code == 200, paused.text
        body = paused.json()
        assert body["is_active"] is False
        assert body["id"] == created["id"]
        assert body["target_url"] == created["target_url"]
        assert body["event_types"] == created["event_types"]
        assert "secret" not in body
        read = await c.get(f"/webhooks/{created['id']}", headers=_auth(_token()))
        assert read.json()["is_active"] is False

        resumed = await c.patch(
            f"/webhooks/{created['id']}", json={"is_active": True}, headers=_auth(_token())
        )
        assert resumed.status_code == 200
        assert resumed.json()["is_active"] is True


async def test_patch_requires_admin(session_factory):
    async with _client(session_factory) as c:
        created = await _register(c)
        resp = await c.patch(
            f"/webhooks/{created['id']}",
            json={"is_active": False},
            headers=_auth(_token(role="user")),
        )
        assert resp.status_code == 403
        assert resp.json()["detail"] == "Admin or superadmin role required"
        unauth = await c.patch(f"/webhooks/{created['id']}", json={"is_active": False})
        assert unauth.status_code in (401, 403)
        still = await c.get(f"/webhooks/{created['id']}", headers=_auth(_token()))
        assert still.json()["is_active"] is True


async def test_patch_unknown_webhook_is_404(session_factory):
    async with _client(session_factory) as c:
        resp = await c.patch(
            f"/webhooks/{uuid.uuid4()}", json={"is_active": False}, headers=_auth(_token())
        )
    assert resp.status_code == 404
    assert resp.json() == {"detail": "Webhook not found"}


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"is_active": None},
        {"is_active": "false"},
        {"is_active": 0},
        {"is_active": False, "target_url": "https://other.example/h"},
        {"is_active": False, "event_types": ["reservation.failed"]},
        {"is_active": False, "secret": "new"},
    ],
)
async def test_patch_refuses_anything_but_a_boolean_is_active(session_factory, body):
    async with _client(session_factory) as c:
        created = await _register(c)
        resp = await c.patch(f"/webhooks/{created['id']}", json=body, headers=_auth(_token()))
        assert resp.status_code == 422, resp.text
        after = await c.get(f"/webhooks/{created['id']}", headers=_auth(_token()))
        assert after.json()["is_active"] is True
        assert after.json()["target_url"] == "https://x.example/h"


async def test_patch_keeps_the_delivery_ledger(session_factory):
    async with _client(session_factory) as c:
        created = await _register(c)
        async with session_factory() as s:
            s.add(
                WebhookDelivery(
                    subscription_id=uuid.UUID(created["id"]),
                    event_id="evt-kept",
                    event_type="reservation.created",
                    status="dead",
                    attempts=3,
                    response_status=500,
                    last_error="upstream answered HTTP 500",
                )
            )
            await s.commit()
        await c.patch(
            f"/webhooks/{created['id']}", json={"is_active": False}, headers=_auth(_token())
        )
        ledger = await c.get(f"/webhooks/{created['id']}/deliveries", headers=_auth(_token()))
    assert ledger.status_code == 200
    assert [d["event_id"] for d in ledger.json()] == ["evt-kept"]


async def test_paused_subscription_gets_no_new_event_and_nothing_queued(
    session_factory, monkeypatch
):
    """A paused subscription is left out of every later event, with no ledger row,
    and resuming does not replay what it missed; the next event reaches it."""
    from app.services.nats_consumer import handle_event

    record = _install_fake_httpx(monkeypatch, status_code=200)
    async with _client(session_factory) as c:
        created = await _register(c)
        await c.patch(
            f"/webhooks/{created['id']}", json={"is_active": False}, headers=_auth(_token())
        )
        missed = {"event": "reservation.created", "event_id": "evt-missed"}
        await handle_event(missed, json.dumps(missed).encode(), session_factory, "evt-missed")
        assert record["calls"] == []
        assert await _deliveries(session_factory, uuid.UUID(created["id"])) == []

        await c.patch(
            f"/webhooks/{created['id']}", json={"is_active": True}, headers=_auth(_token())
        )
        after = {"event": "reservation.created", "event_id": "evt-after"}
        await handle_event(after, json.dumps(after).encode(), session_factory, "evt-after")

    assert len(record["calls"]) == 1
    rows = await _deliveries(session_factory, uuid.UUID(created["id"]))
    assert [(r.event_id, r.status) for r in rows] == [("evt-after", "delivered")]


async def test_delivery_loaded_before_a_pause_finishes_its_attempts(session_factory, monkeypatch):
    """A delivery whose target was loaded before the pause is not interrupted: it
    makes its remaining attempts and records its row (the pause binds from the
    next event's target load)."""
    record = _install_fake_httpx(monkeypatch, status_code=500)
    target = await _make_target(session_factory, ["reservation.created"])
    async with session_factory() as s:
        sub = await s.get(WebhookSubscription, target.id)
        sub.is_active = False
        await s.commit()

    result = await deliver_one(
        session_factory,
        target,
        b'{"event_id":"evt-inflight"}',
        "evt-inflight",
        "reservation.created",
        timeout=1.0,
        attempts=2,
    )
    assert result == "dead"
    assert len(record["calls"]) == 2
    rows = await _deliveries(session_factory, target.id)
    assert [(r.event_id, r.status, r.attempts) for r in rows] == [("evt-inflight", "dead", 2)]


# --- ledger paths without a test before issue #1081 ------------------------


async def _seed_row(session_factory, subscription_id, event_id, *, status, attempts=3):
    async with session_factory() as s:
        row = WebhookDelivery(
            subscription_id=subscription_id,
            event_id=event_id,
            event_type="reservation.created",
            status=status,
            attempts=attempts,
            response_status=500,
            last_error="upstream answered HTTP 500",
        )
        s.add(row)
        await s.commit()
        return row.id


async def test_redelivered_event_with_dead_row_is_retried_and_overwrites_it(
    session_factory, monkeypatch
):
    """INTEG-HOOK-15: a `dead` row does not block a redelivery; the event is POSTed
    again and the SAME row takes the new outcome and a fresh attempt count."""
    record = _install_fake_httpx(monkeypatch, status_code=200)
    target = await _make_target(session_factory, ["reservation.created"])
    row_id = await _seed_row(session_factory, target.id, "evt-dead", status="dead", attempts=3)

    result = await deliver_one(
        session_factory, target, b"{}", "evt-dead", "reservation.created", timeout=1.0, attempts=3
    )
    assert result == "delivered"
    assert len(record["calls"]) == 1
    rows = await _deliveries(session_factory, target.id)
    assert len(rows) == 1
    assert rows[0].id == row_id
    assert rows[0].status == "delivered"
    assert rows[0].attempts == 1
    assert rows[0].response_status == 200
    assert rows[0].last_error is None
    assert rows[0].delivered_at is not None


async def test_redelivered_event_with_dead_row_that_fails_again_resets_attempts(
    session_factory, monkeypatch
):
    record = _install_fake_httpx(monkeypatch, raise_exc=httpx.ConnectError("refused"))
    target = await _make_target(session_factory, ["reservation.created"])
    row_id = await _seed_row(session_factory, target.id, "evt-dead2", status="dead", attempts=3)

    result = await deliver_one(
        session_factory,
        target,
        b"{}",
        "evt-dead2",
        "reservation.created",
        timeout=1.0,
        attempts=2,
    )
    assert result == "dead"
    assert len(record["calls"]) == 2
    rows = await _deliveries(session_factory, target.id)
    assert [(r.id, r.status, r.attempts) for r in rows] == [(row_id, "dead", 2)]
    # The previous answer's status is not carried over: this pass got no answer.
    assert rows[0].response_status is None
    assert rows[0].last_error == "delivery failed (ConnectError)"


async def test_concurrent_delivery_that_wrote_first_wins_the_ledger_row(
    session_factory, monkeypatch, caplog
):
    """INTEG-HOOK-16: when another delivery of the same (subscription, event) writes
    its row while this one is POSTing, this insert loses on the unique index, is
    rolled back and logged, and the delivery returns its own outcome without
    raising. The ledger keeps the winner's row only."""
    target = await _make_target(session_factory, ["reservation.created"])
    record = {"calls": 0}

    class _RacingClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, content=None, headers=None):
            record["calls"] += 1
            # The concurrent delivery records its row while this POST is in flight.
            async with session_factory() as other:
                other.add(
                    WebhookDelivery(
                        subscription_id=target.id,
                        event_id="evt-race",
                        event_type="reservation.created",
                        status="dead",
                        attempts=3,
                        response_status=503,
                        last_error="upstream answered HTTP 503",
                    )
                )
                await other.commit()
            return _FakeResponse(200)

    monkeypatch.setattr(delivery_mod.httpx, "AsyncClient", _RacingClient)
    caplog.set_level("INFO", logger=delivery_mod.logger.name)

    result = await deliver_one(
        session_factory, target, b"{}", "evt-race", "reservation.created", timeout=1.0, attempts=3
    )

    assert result == "delivered"
    assert record["calls"] == 1
    rows = await _deliveries(session_factory, target.id)
    assert [(r.status, r.attempts, r.response_status) for r in rows] == [("dead", 3, 503)]
    races = [r for r in caplog.records if "row race" in r.getMessage()]
    assert len(races) == 1
    assert races[0].levelname == "INFO"


async def test_subscription_delete_cascades_to_ledger_rows_when_fks_are_enforced():
    """INTEG-HOOK-8: the model declares ON DELETE CASCADE on the ledger's foreign
    key. SQLite enforces it only with PRAGMA foreign_keys=ON, so this test turns
    it on; the Postgres schema is checked by the live integration test
    `test_deleting_a_subscription_deletes_its_ledger_rows`."""
    from sqlalchemy import event, func, select

    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine.sync_engine, "connect")
    def _fk_on(dbapi_conn, _record):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        target = await _make_target(factory, ["reservation.created"])
        await _seed_row(factory, target.id, "evt-c1", status="delivered")
        await _seed_row(factory, target.id, "evt-c2", status="dead")
        other = await _make_target(factory, ["reservation.created"])
        await _seed_row(factory, other.id, "evt-c1", status="delivered")

        async with factory() as s:
            await s.execute(
                WebhookSubscription.__table__.delete().where(WebhookSubscription.id == target.id)
            )
            await s.commit()
            remaining = (
                await s.execute(
                    select(WebhookDelivery.subscription_id, func.count()).group_by(
                        WebhookDelivery.subscription_id
                    )
                )
            ).all()
        assert remaining == [(other.id, 1)]
    finally:
        await engine.dispose()
