"""Webhook signing keys live in the secrets service (issue #1106, INTEG-HOOK-24 to
INTEG-HOOK-28).

The invariant: no webhook signing key is readable from the integration schema
without key material. Every writer and reader is covered here:

- the client module (app/services/signing_keys.py) against the REAL shared
  transport (`herd_common.internal_client.call_service`) over an httpx mock
  transport, so the URL, the auth header, the body, and every answer's
  classification are pinned;
- registration, deletion, and delivery through the real routes and the real
  delivery path, with the conftest's in-memory secrets service, in every failure
  posture: nothing stored when the store fails, the stored key removed when the row
  cannot be written, nothing deleted when the key cannot be removed, nothing sent
  (and never an empty key) when the key cannot be read, and a redelivery for a key
  that was only unavailable;
- every table of the integration schema read back after a registration, and every
  log record of a full create, deliver, and delete cycle, for the key's text.
"""

import json
import logging
import uuid

import httpx
import jwt
import pytest
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.webhook import WebhookDelivery, WebhookSubscription
from app.routers import webhooks as webhooks_mod
from app.schemas.webhook import WebhookCreate
from app.services import delivery as delivery_mod
from app.services import nats_consumer, signing_keys
from app.services.delivery import KEY_UNAVAILABLE, Target, deliver_one
from app.services.signing_keys import (
    SigningKeyMissing,
    SigningKeyStoreError,
    SigningKeyUnavailable,
    delete_signing_key,
    fetch_signing_key,
    store_signing_key,
)
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from herd_common import internal_client
from herd_common.logging import JSONFormatter
from herd_common.webhooks import WEBHOOK_SIGNATURE_HEADER, sign_body
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

KEY = "k3y-that-must-never-leak-1106"
UNAVAILABLE = "Secrets service unavailable"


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


@pytest.fixture(autouse=True)
def _clear_overrides():
    yield
    app.dependency_overrides.clear()


def _admin_token() -> str:
    return jwt.encode(
        {"sub": str(uuid.uuid4()), "role": "admin"}, settings.secret_key, algorithm="HS256"
    )


def _client(session_factory) -> AsyncClient:
    async def _override_get_db():
        async with session_factory() as s:
            yield s

    app.dependency_overrides[get_db] = _override_get_db
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _register(c, token: str, **extra):
    return await c.post(
        "/webhooks",
        json={
            "target_url": "https://recv.example/hook",
            "event_types": ["reservation.created"],
            **extra,
        },
        headers={"Authorization": f"Bearer {token}"},
    )


async def _subscriptions(session_factory) -> list[WebhookSubscription]:
    async with session_factory() as s:
        return list((await s.execute(select(WebhookSubscription))).scalars().all())


async def _rows(session_factory, subscription_id) -> list[WebhookDelivery]:
    async with session_factory() as s:
        return list(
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


def _install_fake_post(monkeypatch, status_code=200):
    """Replace the delivery module's httpx client; returns the list of POSTs.

    httpx.AsyncClient is one attribute of the one httpx module, so this replaces it
    for every caller; the secrets calls are answered by the conftest's fake before
    they reach httpx."""
    calls = []

    class _Resp:
        def __init__(self):
            self.status_code = status_code

        def raise_for_status(self):
            if self.status_code >= 400:
                raise httpx.HTTPStatusError(
                    "error", request=httpx.Request("POST", "http://x"), response=self
                )

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, content=None, headers=None):
            calls.append({"url": url, "content": content, "headers": headers})
            return _Resp()

    monkeypatch.setattr(delivery_mod.httpx, "AsyncClient", _Client)
    return calls


async def _target_with_key(session_factory, key_id) -> Target:
    async with session_factory() as s:
        sub = WebhookSubscription(
            target_url="https://recv.example/hook",
            event_types=["reservation.created"],
            signing_key_id=key_id,
        )
        s.add(sub)
        await s.commit()
        return Target(id=sub.id, target_url=sub.target_url, signing_key_id=sub.signing_key_id)


async def _deliver(session_factory, target, event_id="evt-1"):
    return await deliver_one(
        session_factory,
        target,
        b'{"event":"reservation.created"}',
        event_id,
        "reservation.created",
        timeout=1.0,
        attempts=2,
    )


# --- the client module against the real transport --------------------------


@pytest.fixture
def wire(monkeypatch):
    """Route signing_keys through the real call_service, answered by `handler`.

    Returns a dict: set `handler` to a function of the httpx.Request returning an
    httpx.Response (or raising); `requests` collects every request sent."""
    state: dict = {"requests": [], "handler": None}
    real_client = httpx.AsyncClient

    def _transport(request: httpx.Request) -> httpx.Response:
        state["requests"].append(request)
        return state["handler"](request)

    def _client(*args, **kwargs):
        return real_client(*args, transport=httpx.MockTransport(_transport), **kwargs)

    monkeypatch.setattr(signing_keys, "call_service", internal_client.call_service)
    monkeypatch.setattr(internal_client.httpx, "AsyncClient", _client)
    return state


async def test_fetch_reads_the_internal_route_with_the_internal_token_only(wire):
    key_id = uuid.uuid4()
    wire["handler"] = lambda r: httpx.Response(
        200, json={"id": str(key_id), "name": "n", "data": {"hmac_key": KEY}}
    )

    assert await fetch_signing_key(key_id) == KEY

    [request] = wire["requests"]
    assert request.method == "GET"
    assert str(request.url) == f"{settings.secrets_service_url}/internal/secrets/{key_id}/value"
    assert request.headers["X-Internal-Token"] == settings.internal_api_token
    assert "Authorization" not in request.headers


def _raise_connect(request):
    raise httpx.ConnectError("connection refused", request=request)


def _raise_timeout(request):
    raise httpx.ReadTimeout("timed out", request=request)


def _answer(code, body=None, raw=None):
    if raw is not None:
        return lambda r: httpx.Response(code, content=raw)
    return lambda r: httpx.Response(code, json=body if body is not None else {})


def _value_body(data):
    return {"id": str(uuid.uuid4()), "name": "n", "data": data}


# Every answer the secrets service (or the network) can give, and how the delivery
# path must read it: retry later (Unavailable) or give up on this event (Missing).
# Neither ever yields a key to sign with.
FETCH_CASES = [
    ("connect-error", _raise_connect, SigningKeyUnavailable, "unreachable, ConnectError"),
    ("timeout", _raise_timeout, SigningKeyUnavailable, "unreachable, ReadTimeout"),
    ("500", _answer(500), SigningKeyUnavailable, "HTTP 500"),
    ("503", _answer(503), SigningKeyUnavailable, "HTTP 503"),
    ("403-token-refused", _answer(403), SigningKeyUnavailable, "HTTP 403"),
    ("401", _answer(401), SigningKeyUnavailable, "HTTP 401"),
    ("400", _answer(400), SigningKeyUnavailable, "HTTP 400"),
    (
        "201-unexpected",
        _answer(201, _value_body({"hmac_key": KEY})),
        SigningKeyUnavailable,
        "HTTP 201",
    ),
    ("200-not-json", _answer(200, raw=b"<html>" + KEY.encode()), SigningKeyUnavailable, "not_json"),
    ("200-list", _answer(200, [KEY]), SigningKeyUnavailable, "wrong_type"),
    ("404", _answer(404), SigningKeyMissing, "HTTP 404"),
    ("409-unreadable", _answer(409), SigningKeyMissing, "HTTP 409"),
    ("200-no-data", _answer(200, {"id": "x"}), SigningKeyMissing, "no usable value"),
    ("200-data-not-object", _answer(200, _value_body(KEY)), SigningKeyMissing, "no usable value"),
    (
        "200-field-missing",
        _answer(200, _value_body({"other": KEY})),
        SigningKeyMissing,
        "no usable value",
    ),
    (
        "200-field-empty",
        _answer(200, _value_body({"hmac_key": ""})),
        SigningKeyMissing,
        "no usable value",
    ),
    (
        "200-field-not-text",
        _answer(200, _value_body({"hmac_key": 7})),
        SigningKeyMissing,
        "no usable value",
    ),
    (
        "200-field-null",
        _answer(200, _value_body({"hmac_key": None})),
        SigningKeyMissing,
        "no usable value",
    ),
]


@pytest.mark.parametrize(
    ("handler", "expected", "reason"),
    [case[1:] for case in FETCH_CASES],
    ids=[case[0] for case in FETCH_CASES],
)
async def test_fetch_classifies_every_answer_and_never_yields_a_key(
    wire, handler, expected, reason
):
    wire["handler"] = handler
    with pytest.raises(expected) as caught:
        await fetch_signing_key(uuid.uuid4())
    exc = caught.value
    assert type(exc) is expected
    assert exc.reason == reason
    assert KEY not in str(exc)
    assert exc.__cause__ is None
    assert exc.__context__ is None


async def test_fetch_without_a_key_id_is_missing_and_sends_nothing(wire):
    wire["handler"] = _answer(200, _value_body({"hmac_key": KEY}))
    with pytest.raises(SigningKeyMissing) as caught:
        await fetch_signing_key(None)
    assert caught.value.reason == "no key id"
    assert wire["requests"] == []


async def test_fetch_without_an_internal_token_is_unavailable_and_sends_nothing(wire, monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", "")
    wire["handler"] = _answer(200, _value_body({"hmac_key": KEY}))
    with pytest.raises(SigningKeyUnavailable) as caught:
        await fetch_signing_key(uuid.uuid4())
    assert caught.value.reason == "internal token not configured"
    assert caught.value.__context__ is None
    assert wire["requests"] == []


async def test_store_posts_the_key_as_the_admin_and_returns_the_new_id(wire):
    subscription_id = uuid.uuid4()
    key_id = uuid.uuid4()
    wire["handler"] = _answer(201, {"id": str(key_id), "name": "n"})

    assert await store_signing_key(subscription_id, KEY, "Bearer admin-token") == key_id

    [request] = wire["requests"]
    assert request.method == "POST"
    assert str(request.url) == f"{settings.secrets_service_url}/secrets"
    assert request.headers["Authorization"] == "Bearer admin-token"
    assert "X-Internal-Token" not in request.headers
    body = json.loads(request.content)
    assert body == {
        "name": f"webhook-signing-key-{subscription_id}",
        "type": "token",
        "description": (
            f"HMAC signing key of webhook subscription {subscription_id}, managed by the "
            "integration service; deleting it stops that subscription's deliveries"
        ),
        "data": {"hmac_key": KEY},
    }


STORE_FAILURES = [
    ("connect-error", _raise_connect, "unreachable, ConnectError"),
    ("timeout", _raise_timeout, "unreachable, ReadTimeout"),
    ("200-not-created", _answer(200, {"id": str(uuid.UUID(int=1))}), "HTTP 200"),
    ("403", _answer(403), "HTTP 403"),
    ("409-name-taken", _answer(409), "HTTP 409"),
    ("422", _answer(422), "HTTP 422"),
    ("503", _answer(503), "HTTP 503"),
    ("201-not-json", _answer(201, raw=b"oops"), "not_json"),
    ("201-list", _answer(201, []), "wrong_type"),
    ("201-no-id", _answer(201, {"name": "n"}), "no usable id"),
    ("201-bad-id", _answer(201, {"id": "not-a-uuid"}), "no usable id"),
]


@pytest.mark.parametrize(
    ("handler", "reason"),
    [case[1:] for case in STORE_FAILURES],
    ids=[case[0] for case in STORE_FAILURES],
)
async def test_store_refuses_every_answer_but_a_201_with_an_id(wire, handler, reason):
    wire["handler"] = handler
    with pytest.raises(SigningKeyStoreError) as caught:
        await store_signing_key(uuid.uuid4(), KEY, "Bearer admin-token")
    assert caught.value.reason == reason
    assert KEY not in str(caught.value)
    # The transport error's request carries the key: it must not ride along.
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


@pytest.mark.parametrize("code", [204, 404])
async def test_delete_sends_the_admin_token_and_accepts_204_and_404(wire, code):
    key_id = uuid.uuid4()
    wire["handler"] = lambda r: httpx.Response(code)
    await delete_signing_key(key_id, "Bearer admin-token")
    [request] = wire["requests"]
    assert request.method == "DELETE"
    assert str(request.url) == f"{settings.secrets_service_url}/secrets/{key_id}"
    assert request.headers["Authorization"] == "Bearer admin-token"
    assert "X-Internal-Token" not in request.headers


DELETE_FAILURES = [
    ("connect-error", _raise_connect, "unreachable, ConnectError"),
    ("200", _answer(200), "HTTP 200"),
    ("403", _answer(403), "HTTP 403"),
    ("409-in-use", _answer(409), "HTTP 409"),
    ("500", _answer(500), "HTTP 500"),
    ("503-inventory-guard", _answer(503), "HTTP 503"),
]


@pytest.mark.parametrize(
    ("handler", "reason"),
    [case[1:] for case in DELETE_FAILURES],
    ids=[case[0] for case in DELETE_FAILURES],
)
async def test_delete_refuses_every_other_answer(wire, handler, reason):
    wire["handler"] = handler
    with pytest.raises(SigningKeyStoreError) as caught:
        await delete_signing_key(uuid.uuid4(), "Bearer admin-token")
    assert caught.value.reason == reason
    assert caught.value.__context__ is None


# --- registration through the route -------------------------------------------


async def test_registration_stores_the_key_in_secrets_and_only_its_id_in_the_row(
    session_factory, fake_secrets
):
    token = _admin_token()
    async with _client(session_factory) as c:
        resp = await _register(c, token, secret=KEY)
    assert resp.status_code == 201, resp.text
    created = resp.json()
    assert created["secret"] == KEY

    [sub] = await _subscriptions(session_factory)
    assert str(sub.id) == created["id"]
    assert fake_secrets.data == {sub.signing_key_id: {"hmac_key": KEY}}
    assert fake_secrets.names[sub.signing_key_id] == f"webhook-signing-key-{sub.id}"
    [(method, path, auth)] = fake_secrets.calls
    assert (method, path) == ("POST", "/secrets")
    assert auth.authorization == f"Bearer {token}"


async def test_no_table_of_the_integration_schema_holds_the_key(session_factory, monkeypatch):
    """The invariant itself: after a registration with an explicit key, a generated
    key, and a delivery that wrote a ledger row, no cell of any table the service
    owns contains either key's text."""
    calls = _install_fake_post(monkeypatch)
    async with _client(session_factory) as c:
        explicit = await _register(c, _admin_token(), secret=KEY)
        generated = await _register(c, _admin_token())
    assert explicit.status_code == generated.status_code == 201
    keys = [KEY, generated.json()["secret"]]

    event = {"event": "reservation.created", "event_id": "evt-scan"}
    await nats_consumer.handle_event(event, json.dumps(event).encode(), session_factory, "evt-scan")
    assert len(calls) == 2

    cells = []
    async with session_factory() as s:
        for table in Base.metadata.sorted_tables:
            rows = (await s.execute(text(f"SELECT * FROM {table.name}"))).all()
            assert rows, table.name
            cells.extend(str(cell) for row in rows for cell in row)
    assert not [cell for cell in cells for key in keys if key in cell]
    assert "secret" not in {c.name for c in WebhookSubscription.__table__.columns}


@pytest.mark.parametrize(
    "failure",
    [{"down": "POST"}, {"answer": 503}, {"answer": 403}, {"answer": 500}],
    ids=["unreachable", "503", "403", "500"],
)
async def test_registration_is_503_and_stores_nothing_when_the_key_cannot_be_stored(
    session_factory, fake_secrets, caplog, failure
):
    if "down" in failure:
        fake_secrets.down.add("POST")
    else:
        fake_secrets.answer["POST"] = (failure["answer"], None)
    caplog.set_level(logging.WARNING, logger="app.routers.webhooks")

    async with _client(session_factory) as c:
        resp = await _register(c, _admin_token(), secret=KEY)

    assert resp.status_code == 503
    assert resp.json() == {"detail": UNAVAILABLE}
    assert await _subscriptions(session_factory) == []
    assert fake_secrets.data == {}
    [record] = [r for r in caplog.records if r.name == "app.routers.webhooks"]
    assert record.action == "webhook_signing_key_store_failed"
    assert KEY not in JSONFormatter("integration").format(record)


class _FailingCommit:
    """A session whose commit raises, as a database lost between the key store and
    the row insert would."""

    def __init__(self):
        self.added = []
        self.rolled_back = False

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        raise RuntimeError("database went away")

    async def rollback(self):
        self.rolled_back = True


_CREDENTIALS = HTTPAuthorizationCredentials(scheme="Bearer", credentials="admin-token")


async def test_a_row_that_cannot_be_written_removes_the_stored_key(fake_secrets):
    db = _FailingCommit()
    body = WebhookCreate(
        target_url="https://recv.example/hook", event_types=["reservation.created"], secret=KEY
    )
    with pytest.raises(RuntimeError, match="database went away"):
        await webhooks_mod.create_webhook(body, {"sub": "x", "role": "admin"}, db, _CREDENTIALS)

    assert db.rolled_back
    assert fake_secrets.data == {}
    assert [(m, p.split("/")[1]) for m, p, _ in fake_secrets.calls] == [
        ("POST", "secrets"),
        ("DELETE", "secrets"),
    ]
    assert fake_secrets.calls[1][2].authorization == "Bearer admin-token"


async def test_a_key_that_cannot_be_removed_after_a_failed_insert_is_logged_by_name(
    fake_secrets, caplog
):
    fake_secrets.down.add("DELETE")
    caplog.set_level(logging.ERROR, logger="app.routers.webhooks")
    db = _FailingCommit()
    body = WebhookCreate(
        target_url="https://recv.example/hook", event_types=["reservation.created"], secret=KEY
    )
    with pytest.raises(RuntimeError, match="database went away"):
        await webhooks_mod.create_webhook(body, {"sub": "x", "role": "admin"}, db, _CREDENTIALS)

    [record] = [r for r in caplog.records if r.name == "app.routers.webhooks"]
    subscription_id = db.added[0].id
    assert record.action == "webhook_signing_key_orphaned"
    assert record.webhook_id == str(subscription_id)
    assert record.getMessage() == (
        "Webhook registration failed after its signing key was stored, and the key could "
        "not be removed (unreachable, ConnectError); delete the secret named "
        f"webhook-signing-key-{subscription_id}"
    )
    assert KEY not in JSONFormatter("integration").format(record)


# --- deletion through the route -------------------------------------------------


async def test_delete_removes_the_key_then_the_row(session_factory, fake_secrets):
    token = _admin_token()
    async with _client(session_factory) as c:
        created = (await _register(c, token, secret=KEY)).json()
        [sub] = await _subscriptions(session_factory)
        resp = await c.delete(
            f"/webhooks/{created['id']}", headers={"Authorization": f"Bearer {token}"}
        )
    assert resp.status_code == 204
    assert await _subscriptions(session_factory) == []
    assert fake_secrets.data == {}
    method, path, auth = fake_secrets.calls[-1]
    assert (method, path) == ("DELETE", f"/secrets/{sub.signing_key_id}")
    assert auth.authorization == f"Bearer {token}"


async def test_delete_of_a_key_already_gone_still_deletes_the_row(session_factory, fake_secrets):
    async with _client(session_factory) as c:
        created = (await _register(c, _admin_token())).json()
        fake_secrets.data.clear()
        resp = await c.delete(
            f"/webhooks/{created['id']}", headers={"Authorization": f"Bearer {_admin_token()}"}
        )
    assert resp.status_code == 204
    assert await _subscriptions(session_factory) == []


@pytest.mark.parametrize(
    "failure",
    [{"down": "DELETE"}, {"answer": 503}, {"answer": 409}, {"answer": 500}],
    ids=["unreachable", "503", "409", "500"],
)
async def test_delete_is_503_and_deletes_nothing_when_the_key_cannot_be_removed(
    session_factory, fake_secrets, caplog, failure
):
    async with _client(session_factory) as c:
        created = (await _register(c, _admin_token(), secret=KEY)).json()
        stored = dict(fake_secrets.data)
        if "down" in failure:
            fake_secrets.down.add("DELETE")
        else:
            fake_secrets.answer["DELETE"] = (failure["answer"], None)
        caplog.set_level(logging.WARNING, logger="app.routers.webhooks")
        resp = await c.delete(
            f"/webhooks/{created['id']}", headers={"Authorization": f"Bearer {_admin_token()}"}
        )
        still = await c.get(
            f"/webhooks/{created['id']}", headers={"Authorization": f"Bearer {_admin_token()}"}
        )
    assert resp.status_code == 503
    assert resp.json() == {"detail": UNAVAILABLE}
    assert still.status_code == 200
    assert fake_secrets.data == stored
    [record] = [r for r in caplog.records if r.name == "app.routers.webhooks"]
    assert record.action == "webhook_signing_key_delete_failed"
    assert record.webhook_id == created["id"]


async def test_delete_of_a_row_without_a_key_id_calls_no_secrets_route(
    session_factory, fake_secrets
):
    """A row migration 0003 paused has no key id: the delete has nothing to remove."""
    async with session_factory() as s:
        sub = WebhookSubscription(
            target_url="https://recv.example/hook", event_types=["reservation.created"]
        )
        s.add(sub)
        await s.commit()
    async with session_factory() as db:
        resp = await webhooks_mod.delete_webhook(sub.id, {"role": "admin"}, db, _CREDENTIALS)
    assert resp.status_code == 204
    assert fake_secrets.calls == []
    assert await _subscriptions(session_factory) == []


async def test_delete_direct_503_raises_with_the_fixed_detail(session_factory, fake_secrets):
    key_id = fake_secrets.put(KEY)
    target = await _target_with_key(session_factory, key_id)
    fake_secrets.answer["DELETE"] = (503, None)
    async with session_factory() as db:
        with pytest.raises(HTTPException) as caught:
            await webhooks_mod.delete_webhook(target.id, {"role": "admin"}, db, _CREDENTIALS)
    assert caught.value.status_code == 503
    assert caught.value.detail == UNAVAILABLE


# --- delivery ------------------------------------------------------------------


async def test_delivery_reads_the_key_over_the_internal_route_and_signs_with_it(
    session_factory, fake_secrets, monkeypatch
):
    calls = _install_fake_post(monkeypatch)
    key_id = fake_secrets.put(KEY)
    target = await _target_with_key(session_factory, key_id)

    assert await _deliver(session_factory, target) == "delivered"

    [post] = calls
    body = b'{"event":"reservation.created"}'
    assert post["headers"][WEBHOOK_SIGNATURE_HEADER] == sign_body(body, KEY)
    [(method, path, auth)] = fake_secrets.calls
    assert (method, path) == ("GET", f"/internal/secrets/{key_id}/value")
    assert auth.token == settings.internal_api_token


@pytest.mark.parametrize(
    "case",
    ["deleted-in-secrets", "no-key-id", "empty-value", "value-replaced-without-field"],
)
async def test_a_key_that_is_gone_fails_the_delivery_without_sending(
    session_factory, fake_secrets, monkeypatch, caplog, case
):
    calls = _install_fake_post(monkeypatch)
    key_id = None if case == "no-key-id" else fake_secrets.put(KEY)
    if case == "deleted-in-secrets":
        fake_secrets.data.clear()
    elif case == "empty-value":
        fake_secrets.data[key_id] = {"hmac_key": ""}
    elif case == "value-replaced-without-field":
        fake_secrets.data[key_id] = {"other": KEY}
    target = await _target_with_key(session_factory, key_id)
    caplog.set_level(logging.WARNING, logger="app.services.delivery")

    assert await _deliver(session_factory, target) == "failed"

    assert calls == []
    [row] = await _rows(session_factory, target.id)
    assert (row.status, row.attempts, row.response_status, row.last_error) == (
        "failed",
        0,
        None,
        "signing key not found",
    )
    [record] = [r for r in caplog.records if r.name == "app.services.delivery"]
    assert record.action == "webhook_signing_key_missing"
    assert KEY not in JSONFormatter("integration").format(record)


@pytest.mark.parametrize(
    "failure",
    [{"down": "GET"}, {"answer": 503}, {"answer": 500}, {"answer": 403}],
    ids=["unreachable", "503", "500", "403"],
)
async def test_an_unavailable_key_fails_the_delivery_without_sending_and_asks_for_a_retry(
    session_factory, fake_secrets, monkeypatch, caplog, failure
):
    calls = _install_fake_post(monkeypatch)
    target = await _target_with_key(session_factory, fake_secrets.put(KEY))
    if "down" in failure:
        fake_secrets.down.add("GET")
    else:
        fake_secrets.answer["GET"] = (failure["answer"], None)
    caplog.set_level(logging.WARNING, logger="app.services.delivery")

    assert await _deliver(session_factory, target) == KEY_UNAVAILABLE

    assert calls == []
    [row] = await _rows(session_factory, target.id)
    assert (row.status, row.attempts, row.response_status, row.last_error) == (
        "failed",
        0,
        None,
        "signing key unavailable",
    )
    [record] = [r for r in caplog.records if r.name == "app.services.delivery"]
    assert record.action == "webhook_signing_key_unavailable"


class _Msg:
    def __init__(self, data: bytes, num_delivered: int = 1):
        self.data = data
        self.acked = False
        self.nak_delay = None

        class _Meta:
            pass

        self.metadata = _Meta()
        self.metadata.num_delivered = num_delivered
        self.metadata.stream = "HERD_RESERVATIONS"
        self.metadata.sequence = type("S", (), {"stream": 1})()

    async def ack(self):
        self.acked = True

    async def nak(self, delay=None):
        self.nak_delay = delay


class _Js:
    def __init__(self):
        self.published = []

    async def publish(self, subject, payload):
        self.published.append((subject, payload))


async def test_an_unavailable_key_naks_the_event_and_the_redelivery_sends_only_what_is_owed(
    session_factory, fake_secrets, monkeypatch
):
    """Two subscriptions; the secrets service cannot read the second one's key. The
    first is delivered, the message is NAK'd, and the redelivery (key readable again)
    sends the second without sending the first twice."""
    calls = _install_fake_post(monkeypatch)
    first = await _target_with_key(session_factory, fake_secrets.put("key-one"))
    second_key = fake_secrets.put("key-two")
    second = await _target_with_key(session_factory, second_key)
    payload = json.dumps({"event": "reservation.created", "event_id": "evt-retry"}).encode()

    fake_secrets.failing_reads.add(second_key)

    msg = _Msg(payload)
    js = _Js()
    outcome = await nats_consumer.process_message(
        msg, js, nats_consumer.handle_event, session_factory
    )
    assert outcome == "nak"
    assert not msg.acked
    assert msg.nak_delay == nats_consumer.NATS_NAK_BACKOFF_SECONDS[0]
    assert [c["url"] for c in calls] == [first.target_url]
    [first_row] = await _rows(session_factory, first.id)
    [second_row] = await _rows(session_factory, second.id)
    assert first_row.status == "delivered"
    assert (second_row.status, second_row.last_error) == ("failed", "signing key unavailable")

    fake_secrets.failing_reads.clear()
    redelivered = _Msg(payload, num_delivered=2)
    outcome = await nats_consumer.process_message(
        redelivered, js, nats_consumer.handle_event, session_factory
    )
    assert outcome == "ack"
    assert len(calls) == 2
    assert calls[1]["headers"][WEBHOOK_SIGNATURE_HEADER] == sign_body(payload, "key-two")
    [second_row] = await _rows(session_factory, second.id)
    assert (second_row.status, second_row.last_error) == ("delivered", None)
    [first_row] = await _rows(session_factory, first.id)
    assert first_row.status == "delivered"
    assert js.published == []


async def test_a_key_still_unavailable_at_the_last_delivery_is_dead_lettered(
    session_factory, fake_secrets, monkeypatch
):
    calls = _install_fake_post(monkeypatch)
    await _target_with_key(session_factory, fake_secrets.put(KEY))
    fake_secrets.down.add("GET")
    payload = json.dumps({"event": "reservation.created", "event_id": "evt-dlq"}).encode()
    msg = _Msg(payload, num_delivered=nats_consumer.NATS_MAX_DELIVER)
    js = _Js()

    outcome = await nats_consumer.process_message(
        msg, js, nats_consumer.handle_event, session_factory
    )

    assert outcome == "dlq"
    assert msg.acked
    assert js.published == [(nats_consumer.NATS_DLQ_SUBJECT, payload)]
    assert calls == []


async def test_a_missing_key_does_not_nak_the_event(session_factory, fake_secrets, monkeypatch):
    """A key that is gone is not retried by redelivery: the event is acked."""
    _install_fake_post(monkeypatch)
    await _target_with_key(session_factory, None)
    payload = json.dumps({"event": "reservation.created", "event_id": "evt-gone"}).encode()
    msg = _Msg(payload)

    outcome = await nats_consumer.process_message(
        msg, _Js(), nats_consumer.handle_event, session_factory
    )

    assert outcome == "ack"
    assert msg.nak_delay is None


def test_the_retry_exception_carries_fixed_text_only():
    assert str(nats_consumer.SigningKeyRetry()) == (
        "a webhook signing key could not be read; the event is retried"
    )


# --- logs ------------------------------------------------------------------------


async def test_no_log_record_of_a_full_cycle_holds_the_key(session_factory, monkeypatch, caplog):
    """Create, deliver (once with the secrets service down, once up), and delete;
    every record any logger wrote, formatted the way the service writes it, is
    free of the key."""
    _install_fake_post(monkeypatch, status_code=500)
    monkeypatch.setattr(delivery_mod, "RETRY_INITIAL_DELAY", 0)
    monkeypatch.setattr(delivery_mod, "RETRY_MAX_DELAY", 0)
    monkeypatch.setattr(settings, "webhook_delivery_attempts", 2)
    caplog.set_level(logging.DEBUG)
    token = _admin_token()
    async with _client(session_factory) as c:
        created = (await _register(c, token, secret=KEY)).json()
        fake = signing_keys.call_service
        fake.down.add("GET")
        payload = json.dumps({"event": "reservation.created", "event_id": "evt-log"}).encode()
        await nats_consumer.process_message(
            _Msg(payload), _Js(), nats_consumer.handle_event, session_factory
        )
        fake.down.clear()
        await nats_consumer.process_message(
            _Msg(payload, num_delivered=2), _Js(), nats_consumer.handle_event, session_factory
        )
        fake.down.add("DELETE")
        refused = await c.delete(
            f"/webhooks/{created['id']}", headers={"Authorization": f"Bearer {token}"}
        )
        fake.down.clear()
        deleted = await c.delete(
            f"/webhooks/{created['id']}", headers={"Authorization": f"Bearer {token}"}
        )
    assert refused.status_code == 503
    assert deleted.status_code == 204
    actions = {getattr(r, "action", None) for r in caplog.records}
    assert {
        "webhook_signing_key_unavailable",
        "nats_message_nak",
        "webhook_delivery_dead",
        "webhook_signing_key_delete_failed",
    } <= actions
    formatter = JSONFormatter("integration")
    assert not [r.name for r in caplog.records if KEY in formatter.format(r)]


async def test_a_refused_destination_reads_no_key(session_factory, fake_secrets, monkeypatch):
    """The destination check runs first: a delivery that is refused there never
    asks the secrets service for the key."""
    from app.services import destination

    calls = _install_fake_post(monkeypatch)
    monkeypatch.setattr(destination, "resolver", lambda _host: ["10.0.0.5"])
    target = await _target_with_key(session_factory, fake_secrets.put(KEY))

    assert await _deliver(session_factory, target) == "failed"

    assert calls == []
    assert fake_secrets.calls == []
    [row] = await _rows(session_factory, target.id)
    assert row.last_error == "destination not allowed"
