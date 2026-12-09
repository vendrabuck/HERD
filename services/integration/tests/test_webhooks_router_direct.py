"""Direct-call unit tests for app.routers.webhooks.

test_webhooks.py already exercises the router through the ASGI app via
httpx.AsyncClient, but coverage.py's tracer loses line attribution for async
endpoint bodies driven through ASGITransport on this stack (documented HERD
async-coverage artifact: post-await lines and SQLAlchemy async-greenlet DB
work are not attributed to the tracer, even though a passing assertion proves
the line ran). Calling the route functions directly, the same way
app.routers.reservations tests call facade helpers, gets accurate line
attribution for the branches ASGI tests already exercise, plus covers
`_principal_id`'s exception path and the test-only echo sink that has no ASGI
coverage at all (it is registered only when webhook_test_sink_enabled=True).
"""

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from app.database import Base
from app.models.webhook import WebhookDelivery, WebhookSubscription
from app.routers import webhooks as webhooks_mod
from fastapi import HTTPException
from sqlalchemy import update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool, StaticPool

from tests._fresh_process import run_fresh


@pytest.fixture
async def session_factory():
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


# The admin's bearer value, which create and delete forward to the secrets service.


def _payload(role: str = "admin", sub: str | None = None) -> dict:
    return {"sub": sub or str(uuid.uuid4()), "role": role}


# --- _principal_id ----------------------------------------------------------


def test_principal_id_parses_valid_sub():
    uid = uuid.uuid4()
    assert webhooks_mod._principal_id({"sub": str(uid)}) == uid


def test_principal_id_none_when_sub_missing():
    assert webhooks_mod._principal_id({}) is None


def test_principal_id_none_on_malformed_sub():
    """A `sub` claim that is not a valid UUID must not raise; it degrades to
    an unattributed webhook rather than 500ing the create call."""
    assert webhooks_mod._principal_id({"sub": "not-a-uuid"}) is None


# --- create_webhook ----------------------------------------------------------


async def test_create_webhook_direct_sets_created_by_from_sub(session_factory):
    admin_id = uuid.uuid4()
    async with session_factory() as db:
        from app.schemas.webhook import WebhookCreate

        body = WebhookCreate(
            target_url="https://x.example/hook",
            event_types=["reservation.created"],
        )
        result = await webhooks_mod.create_webhook(body, _payload(sub=str(admin_id)), db)

    assert result.created_by == admin_id
    assert result.target_url == "https://x.example/hook"
    assert result.secret  # generated since none was supplied
    assert result.is_active is True


# --- list_webhooks ------------------------------------------------------------


async def test_list_webhooks_direct_orders_newest_first(session_factory):
    # SQLite's `func.now()` server_default has only second resolution, so two
    # inserts made microseconds apart can tie; pin explicit created_at values
    # so the ordering assertion tests the ORDER BY clause, not wall-clock luck.
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    async with session_factory() as db:
        older = WebhookSubscription(
            target_url="https://a.example/h",
            event_types=["reservation.created"],
            created_at=base,
        )
        newer = WebhookSubscription(
            target_url="https://b.example/h",
            event_types=["reservation.created"],
            created_at=base + timedelta(minutes=1),
        )
        db.add_all([older, newer])
        await db.commit()

        result = await webhooks_mod.list_webhooks(_payload(), db)

    assert [r.target_url for r in result] == ["https://b.example/h", "https://a.example/h"]
    assert all(not hasattr(r, "secret") for r in result)


async def test_list_webhooks_direct_empty(session_factory):
    async with session_factory() as db:
        result = await webhooks_mod.list_webhooks(_payload(), db)
    assert result == []


# --- get_webhook ---------------------------------------------------------------


async def test_get_webhook_direct_found(session_factory):
    async with session_factory() as db:
        sub = WebhookSubscription(
            target_url="https://x.example/h", event_types=["reservation.created"]
        )
        db.add(sub)
        await db.commit()
        await db.refresh(sub)

        result = await webhooks_mod.get_webhook(sub.id, _payload(), db)

    assert result.id == sub.id
    assert result.target_url == "https://x.example/h"


async def test_get_webhook_direct_404_raises_http_exception(session_factory):
    async with session_factory() as db:
        with pytest.raises(HTTPException) as exc_info:
            await webhooks_mod.get_webhook(uuid.uuid4(), _payload(), db)

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Webhook not found"


# --- update_webhook (issue #1078) ---------------------------------------------


async def test_update_webhook_direct_toggles_is_active(session_factory):
    from app.schemas.webhook import WebhookUpdate

    async with session_factory() as db:
        sub = WebhookSubscription(
            target_url="https://x.example/h",
            event_types=["reservation.created"],
            signing_key_id=uuid.uuid4(),
        )
        db.add(sub)
        await db.commit()
        await db.refresh(sub)

        paused = await webhooks_mod.update_webhook(
            sub.id, WebhookUpdate(is_active=False), _payload(), db
        )
        assert paused.is_active is False
        resumed = await webhooks_mod.update_webhook(
            sub.id, WebhookUpdate(is_active=True), _payload(sub="not-a-uuid"), db
        )
        assert resumed.is_active is True

    async with session_factory() as db2:
        assert (await db2.get(WebhookSubscription, sub.id)).is_active is True


@pytest.fixture
async def file_session_factory(tmp_path):
    """A file-backed SQLite database with a connection per session, so a second
    session's commit is a separate transaction, as another request's is."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/t.db", poolclass=NullPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.mark.parametrize("meanwhile", ["a delete began", "nothing"])
async def test_a_pause_answers_the_row_as_stored_after_its_commit(file_session_factory, meanwhile):
    """INTEG-HOOK-6: the PATCH answer is the subscription as stored once the PATCH
    committed. A delete that marks the row (`delete_started_at`) after the PATCH
    loaded it and before the PATCH commits shows in the answer as `delete_pending`
    true; with nothing in between it is false."""
    from app.schemas.webhook import WebhookUpdate

    async with file_session_factory() as s:
        sub = WebhookSubscription(
            target_url="https://x.example/h",
            event_types=["reservation.created"],
            signing_key_id=uuid.uuid4(),
        )
        s.add(sub)
        await s.commit()
        sid = sub.id

    async with file_session_factory() as db:
        real_commit = db.commit

        async def _commit_after_another_request():
            if meanwhile == "a delete began":
                async with file_session_factory() as other:
                    await other.execute(
                        update(WebhookSubscription)
                        .where(WebhookSubscription.id == sid)
                        .values(delete_started_at=datetime.now(timezone.utc))
                    )
                    await other.commit()
            await real_commit()

        db.commit = _commit_after_another_request
        answer = await webhooks_mod.update_webhook(
            sid, WebhookUpdate(is_active=False), _payload(), db
        )

    marked = meanwhile == "a delete began"
    assert (answer.id, answer.is_active, answer.delete_pending) == (sid, False, marked)
    async with file_session_factory() as s:
        stored = await s.get(WebhookSubscription, sid)
    assert (stored.is_active, stored.delete_started_at is not None) == (False, marked)


async def test_update_webhook_direct_404_raises_http_exception(session_factory):
    from app.schemas.webhook import WebhookUpdate

    async with session_factory() as db:
        with pytest.raises(HTTPException) as exc_info:
            await webhooks_mod.update_webhook(
                uuid.uuid4(), WebhookUpdate(is_active=False), _payload(), db
            )

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Webhook not found"


# --- delete_webhook --------------------------------------------------------------


async def test_delete_webhook_direct_removes_row(session_factory):
    async with session_factory() as db:
        sub = WebhookSubscription(
            target_url="https://x.example/h", event_types=["reservation.created"]
        )
        db.add(sub)
        await db.commit()
        await db.refresh(sub)
        wid = sub.id

        resp = await webhooks_mod.delete_webhook(wid, _payload(), db)
        assert resp.status_code == 204

    async with session_factory() as db2:
        assert await db2.get(WebhookSubscription, wid) is None


async def test_delete_webhook_direct_404_raises_http_exception(session_factory):
    async with session_factory() as db:
        with pytest.raises(HTTPException) as exc_info:
            await webhooks_mod.delete_webhook(uuid.uuid4(), _payload(), db)

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Webhook not found"


# --- echo_receiver (test-only sink) ------------------------------------------


async def test_echo_receiver_reports_received_byte_count():
    """The unauthenticated echo sink is a live-gate affordance with no ASGI
    coverage (it is only mounted when webhook_test_sink_enabled=True); build a
    minimal Request whose body() reads back fixed bytes."""
    from starlette.requests import Request

    body = b'{"event":"reservation.created"}'
    sent = False

    async def _receive():
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/webhooks/echo",
        "headers": [],
    }
    request = Request(scope, receive=_receive)

    result = await webhooks_mod.echo_receiver(request)

    assert result == {"ok": True, "received_bytes": len(body)}


# --- list_deliveries -----------------------------------------------------------


async def test_list_deliveries_direct_404_for_missing_webhook(session_factory):
    async with session_factory() as db:
        with pytest.raises(HTTPException) as exc_info:
            await webhooks_mod.list_deliveries(uuid.uuid4(), 100, _payload(), db)

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Webhook not found"


async def test_list_deliveries_direct_orders_newest_first_and_returns_rows(session_factory):
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    async with session_factory() as db:
        sub = WebhookSubscription(
            target_url="https://x.example/h", event_types=["reservation.created"]
        )
        db.add(sub)
        await db.commit()
        await db.refresh(sub)

        db.add_all(
            [
                WebhookDelivery(
                    subscription_id=sub.id,
                    event_id="evt-1",
                    event_type="reservation.created",
                    status="delivered",
                    attempts=1,
                    response_status=200,
                    created_at=base,
                ),
                WebhookDelivery(
                    subscription_id=sub.id,
                    event_id="evt-2",
                    event_type="reservation.created",
                    status="dead",
                    attempts=3,
                    response_status=500,
                    created_at=base + timedelta(minutes=1),
                ),
            ]
        )
        await db.commit()

        result = await webhooks_mod.list_deliveries(sub.id, 100, _payload(), db)

    assert [r.event_id for r in result] == ["evt-2", "evt-1"]


async def test_list_deliveries_direct_clamps_limit_below_one(session_factory):
    """`limit=max(1, min(limit, 500))`: a caller-supplied 0 (or negative) must
    still return the single newest row, not zero rows straight from SQL LIMIT 0."""
    async with session_factory() as db:
        sub = WebhookSubscription(
            target_url="https://x.example/h", event_types=["reservation.created"]
        )
        db.add(sub)
        await db.commit()
        await db.refresh(sub)

        for i in range(3):
            db.add(
                WebhookDelivery(
                    subscription_id=sub.id,
                    event_id=f"evt-{i}",
                    event_type="reservation.created",
                    status="delivered",
                    attempts=1,
                    response_status=200,
                )
            )
            await db.commit()

        result = await webhooks_mod.list_deliveries(sub.id, 0, _payload(), db)

    assert len(result) == 1


async def test_list_deliveries_direct_clamps_limit_above_500(session_factory):
    async with session_factory() as db:
        sub = WebhookSubscription(
            target_url="https://x.example/h", event_types=["reservation.created"]
        )
        db.add(sub)
        await db.commit()
        await db.refresh(sub)

        for i in range(3):
            db.add(
                WebhookDelivery(
                    subscription_id=sub.id,
                    event_id=f"evt-{i}",
                    event_type="reservation.created",
                    status="delivered",
                    attempts=1,
                    response_status=200,
                )
            )
            await db.commit()

        result = await webhooks_mod.list_deliveries(sub.id, 999999, _payload(), db)

    assert len(result) == 3


# --- echo sink delay and hit counter (issue #944) ------------------------------


def _sink_request(body: bytes, signature: str | None = None):
    from starlette.requests import Request

    sent = False

    async def _receive():
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    headers = [] if signature is None else [(b"x-herd-signature", signature.encode())]
    return Request(
        {"type": "http", "method": "POST", "path": "/webhooks/echo", "headers": headers},
        receive=_receive,
    )


async def test_echo_receiver_records_each_distinct_signature_per_event_id():
    """Issue #1106: the sink keeps the distinct signature headers each event_id
    arrived with, in arrival order, so a live test can check the key a delivery
    was signed with; at most 16 per id, the oldest dropped, and none for an id
    the hit table no longer holds."""
    webhooks_mod._sink_hits.clear()
    webhooks_mod._sink_signatures.clear()
    body = json.dumps({"event_id": "evt-s"}).encode()
    admin = _payload()

    for signature in ("sha256=aa", "sha256=bb", "sha256=aa", None):
        await webhooks_mod.echo_receiver(_sink_request(body, signature))
    assert await webhooks_mod.echo_hits("evt-s", admin) == {
        "event_id": "evt-s",
        "count": 4,
        "signatures": ["sha256=aa", "sha256=bb"],
    }

    for i in range(webhooks_mod._SINK_SIGNATURES_MAX_PER_EVENT + 2):
        await webhooks_mod.echo_receiver(_sink_request(body, f"sha256={i:02x}"))
    kept = (await webhooks_mod.echo_hits("evt-s", admin))["signatures"]
    assert len(kept) == webhooks_mod._SINK_SIGNATURES_MAX_PER_EVENT
    assert kept[-1] == f"sha256={webhooks_mod._SINK_SIGNATURES_MAX_PER_EVENT + 1:02x}"
    assert "sha256=aa" not in kept

    for i in range(webhooks_mod._SINK_HITS_MAX_KEYS):
        await webhooks_mod.echo_receiver(_sink_request(json.dumps({"event_id": str(i)}).encode()))
    assert "evt-s" not in webhooks_mod._sink_signatures
    assert (await webhooks_mod.echo_hits("evt-s", admin))["signatures"] == []


async def test_echo_receiver_counts_arrivals_per_event_id():
    webhooks_mod._sink_hits.clear()
    body = json.dumps({"event_id": "evt-1"}).encode()

    await webhooks_mod.echo_receiver(_sink_request(body))
    await webhooks_mod.echo_receiver(_sink_request(body))
    await webhooks_mod.echo_receiver(_sink_request(b'{"event_id": "evt-2"}'))

    admin = _payload()
    assert (await webhooks_mod.echo_hits("evt-1", admin)) == {
        "event_id": "evt-1",
        "count": 2,
        "signatures": [],
    }
    assert (await webhooks_mod.echo_hits("evt-2", admin))["count"] == 1
    assert (await webhooks_mod.echo_hits("never-sent", admin))["count"] == 0


async def test_echo_receiver_ignores_bodies_without_a_string_event_id():
    webhooks_mod._sink_hits.clear()

    for body in (b"not json", b"[]", b'{"event_id": 5}', b"{}"):
        await webhooks_mod.echo_receiver(_sink_request(body))

    assert not webhooks_mod._sink_hits


async def test_echo_receiver_hit_table_is_bounded():
    """INTEG-SINK-3: at most 1000 ids, the oldest dropped first. The bound is the
    spec's number, not the module's constant, so a changed constant fails here."""
    webhooks_mod._sink_hits.clear()
    webhooks_mod._sink_signatures.clear()
    admin = _payload()
    for i in range(1000):
        await webhooks_mod.echo_receiver(_sink_request(json.dumps({"event_id": str(i)}).encode()))
    assert len(webhooks_mod._sink_hits) == 1000
    assert (await webhooks_mod.echo_hits("0", admin))["count"] == 1

    await webhooks_mod.echo_receiver(_sink_request(b'{"event_id": "1000"}'))
    assert len(webhooks_mod._sink_hits) == 1000
    assert (await webhooks_mod.echo_hits("0", admin))["count"] == 0
    assert (await webhooks_mod.echo_hits("1", admin))["count"] == 1
    assert (await webhooks_mod.echo_hits("1000", admin))["count"] == 1


async def test_echo_receiver_keeps_at_most_16_signatures_per_event_id():
    """INTEG-SINK-3: 16 distinct signatures are all kept, in arrival order; the
    17th drops the oldest."""
    webhooks_mod._sink_hits.clear()
    webhooks_mod._sink_signatures.clear()
    admin = _payload()
    body = json.dumps({"event_id": "evt-16"}).encode()
    sent = [f"sha256={i:02x}" for i in range(17)]
    for signature in sent[:16]:
        await webhooks_mod.echo_receiver(_sink_request(body, signature))
    assert (await webhooks_mod.echo_hits("evt-16", admin))["signatures"] == sent[:16]

    await webhooks_mod.echo_receiver(_sink_request(body, sent[16]))
    assert (await webhooks_mod.echo_hits("evt-16", admin))["signatures"] == sent[1:]


async def test_echo_receiver_delay_ms_sleeps_and_is_clamped(monkeypatch):
    """INTEG-SINK-2: `delay_ms` clamped into 0 to 10000, so 10000 and anything above
    it sleep 10 seconds and a negative one not at all."""
    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr(webhooks_mod.asyncio, "sleep", fake_sleep)

    for delay_ms in (0, 6000, 9_999, 10_000, 10_001, 10**9, -5):
        await webhooks_mod.echo_receiver(_sink_request(b"{}"), delay_ms=delay_ms)

    assert slept == [6.0, 9.999, 10.0, 10.0, 10.0]


async def test_echo_receiver_answers_without_sleeping_when_no_delay_is_asked(monkeypatch):
    """Through the route, a POST without `delay_ms` is answered at once."""
    from httpx import ASGITransport, AsyncClient

    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)

    webhooks_mod._sink_hits.clear()
    monkeypatch.setattr(webhooks_mod.asyncio, "sleep", fake_sleep)
    async with AsyncClient(transport=ASGITransport(app=_sink_app()), base_url="http://t") as c:
        resp = await c.post("/webhooks/echo", content=b'{"event_id": "evt-now"}')
    assert resp.status_code == 200
    assert slept == []


def _routes(routes) -> list[tuple[str, set[str]]]:
    """(path, methods) of every route the app serves. FastAPI 0.16x keeps an included
    router as one wrapper entry in ``app.routes`` and exposes its routes, with their
    full paths, through ``effective_candidates()``; older releases list the routes
    themselves. Both shapes are walked, so the check does not depend on the release."""
    found: list[tuple[str, set[str]]] = []
    for route in routes:
        if hasattr(route, "effective_candidates"):
            found.extend(_routes(route.effective_candidates()))
        else:
            original = getattr(route, "original_route", route)
            found.append(
                (getattr(route, "path", ""), set(getattr(original, "methods", None) or ()))
            )
    return found


def test_sink_routes_stay_out_of_the_published_schema():
    from fastapi import FastAPI

    app = FastAPI()
    app.include_router(webhooks_mod.test_sink_router)

    paths = {path for path, _ in _routes(app.routes)}
    assert "/webhooks/echo" in paths
    assert "/webhooks/echo/hits" in paths
    assert not [p for p in app.openapi()["paths"] if p.startswith("/webhooks/echo")]


# The service's app, imported in a fresh process with the environment given, posts
# one delivery-shaped body to the sink path and prints the status it got.
_SINK_PROBE = """
import asyncio
from httpx import ASGITransport, AsyncClient
from app.main import app

async def main():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.post("/webhooks/echo", content=b'{"event_id": "evt-probe"}')
    print(resp.status_code)

asyncio.run(main())
"""


@pytest.mark.parametrize(
    "enabled,status", [(None, 405), ("false", 405), ("true", 200)], ids=["unset", "false", "true"]
)
def test_the_sink_is_served_only_when_the_setting_enables_it(tmp_path, enabled, status):
    """INTEG-SINK-1, through the real app as a process starts it: with
    WEBHOOK_TEST_SINK_ENABLED unset or false no sink route exists (the path is only
    the subscription route's `/{webhook_id}`, which takes no POST); with it true the
    sink answers. The process's environment holds nothing else the developer
    exported (tests/_fresh_process.py)."""
    setting = {} if enabled is None else {"WEBHOOK_TEST_SINK_ENABLED": enabled}
    assert run_fresh(_SINK_PROBE, tmp_path, **setting)[-1] == str(status)


# --- test sink gate (issue #1107) ---------------------------------------------


def _sink_app():
    from fastapi import FastAPI

    app = FastAPI()
    app.include_router(webhooks_mod.test_sink_router)
    return app


def _sink_token(role: str) -> str:
    import jwt
    from app.config import settings

    return jwt.encode(
        {"sub": str(uuid.uuid4()), "role": role}, settings.secret_key, algorithm="HS256"
    )


@pytest.mark.parametrize(
    "header",
    [
        {"X-Forwarded-For": "192.168.1.27"},
        {"X-Real-Ip": "192.168.1.27"},
        {"X-Forwarded-For": "192.168.1.27", "X-Real-Ip": "192.168.1.27"},
    ],
)
async def test_echo_receiver_refuses_a_request_that_came_through_the_gateway(header):
    from httpx import ASGITransport, AsyncClient

    webhooks_mod._sink_hits.clear()
    async with AsyncClient(transport=ASGITransport(app=_sink_app()), base_url="http://t") as c:
        resp = await c.post(
            "/webhooks/echo", content=json.dumps({"event_id": "evt-gw"}), headers=header
        )
    assert resp.status_code == 403
    assert resp.json() == {
        "detail": "The test sink accepts deliveries from inside the stack network only"
    }
    # Refused before the body is read: nothing is counted.
    assert "evt-gw" not in webhooks_mod._sink_hits


async def test_echo_receiver_accepts_a_direct_in_network_delivery():
    """The delivery worker's own POST carries only the signing headers."""
    from httpx import ASGITransport, AsyncClient

    webhooks_mod._sink_hits.clear()
    webhooks_mod._sink_signatures.clear()
    body = json.dumps({"event_id": "evt-direct"}).encode()
    async with AsyncClient(transport=ASGITransport(app=_sink_app()), base_url="http://t") as c:
        resp = await c.post(
            "/webhooks/echo",
            content=body,
            headers={"Content-Type": "application/json", "X-HERD-Signature": "sha256=00"},
        )
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "received_bytes": len(body)}
    assert webhooks_mod._sink_hits["evt-direct"] == 1
    assert webhooks_mod._sink_signatures["evt-direct"] == ["sha256=00"]


async def test_echo_hits_requires_an_admin_token():
    from httpx import ASGITransport, AsyncClient

    webhooks_mod._sink_hits.clear()
    webhooks_mod._sink_hits["evt-h"] = 3
    async with AsyncClient(transport=ASGITransport(app=_sink_app()), base_url="http://t") as c:
        anonymous = await c.get("/webhooks/echo/hits", params={"event_id": "evt-h"})
        user = await c.get(
            "/webhooks/echo/hits",
            params={"event_id": "evt-h"},
            headers={"Authorization": f"Bearer {_sink_token('user')}"},
        )
        admin = await c.get(
            "/webhooks/echo/hits",
            params={"event_id": "evt-h"},
            headers={"Authorization": f"Bearer {_sink_token('admin')}"},
        )
    assert anonymous.status_code in (401, 403)
    assert "count" not in anonymous.text
    assert user.status_code == 403
    assert user.json() == {"detail": "Admin or superadmin role required"}
    assert admin.status_code == 200
    assert admin.json() == {"event_id": "evt-h", "count": 3, "signatures": []}
