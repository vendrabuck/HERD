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

import ast
import asyncio
import json
import logging
import uuid
from pathlib import Path

import httpx
import jwt
import pytest
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.webhook import WebhookDelivery, WebhookSubscription
from app.routers import webhooks as webhooks_mod
from app.schemas.webhook import WebhookCreate, WebhookUpdate
from app.services import delivery as delivery_mod
from app.services import nats_consumer, signing_keys
from app.services.delivery import KEY_UNAVAILABLE, Target, deliver_one
from app.services.signing_keys import (
    SigningKeyInUse,
    SigningKeyMissing,
    SigningKeyStoreError,
    SigningKeyUnavailable,
    delete_signing_key,
    fetch_signing_key,
    store_signing_key,
)
from fastapi import HTTPException
from herd_common import internal_client
from herd_common.logging import JSONFormatter
from herd_common.webhooks import WEBHOOK_SIGNATURE_HEADER, sign_body
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

KEY = "k3y-that-must-never-leak-1106"
# The subscription every wire-level read is made for; its key's secret is named
# webhook-signing-key-<this id>.
SUBSCRIPTION_ID = uuid.UUID("00000000-0000-4000-8000-000000001106")
UNAVAILABLE = "Secrets service unavailable"
IN_USE = (
    "The signing key of this subscription is the credential of at least one hypervisor "
    "in inventory; point each such hypervisor at another secret or delete it, then "
    "delete the subscription again"
)
NO_KEY = "This subscription has no signing key; delete it and register it again"


@pytest.fixture
async def session_factory(tmp_path):
    """A file-backed SQLite database with a connection per session (NullPool).

    The fan-out tests run two deliveries at once, each in its own session, as
    Postgres runs them. An in-memory database under StaticPool would give both
    sessions the one shared connection, so one session's commit or rollback would
    end the other's open transaction and drop its insert."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/t.db", poolclass=NullPool)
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


async def _target_with_key(
    session_factory, key_id, subscription_id=None, *, is_active=True
) -> Target:
    async with session_factory() as s:
        sub = WebhookSubscription(
            id=subscription_id or uuid.uuid4(),
            target_url="https://recv.example/hook",
            event_types=["reservation.created"],
            signing_key_id=key_id,
            is_active=is_active,
        )
        s.add(sub)
        await s.commit()
        return Target(id=sub.id, target_url=sub.target_url, signing_key_id=sub.signing_key_id)


async def _keyed_target(session_factory, fake, value: str, *, is_active=True) -> Target:
    """A subscription whose key `value` is stored in the fake under the
    subscription's own key name, as a registration stores it."""
    subscription_id = uuid.uuid4()
    return await _target_with_key(
        session_factory, fake.put(value, subscription_id), subscription_id, is_active=is_active
    )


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
        200,
        json={
            "id": str(key_id),
            "name": f"webhook-signing-key-{SUBSCRIPTION_ID}",
            "data": {"hmac_key": KEY},
        },
    )

    assert await fetch_signing_key(key_id, SUBSCRIPTION_ID) == KEY

    [request] = wire["requests"]
    assert request.method == "GET"
    assert str(request.url) == f"{settings.secrets_service_url}/internal/secrets/{key_id}/value"
    assert request.headers["X-Internal-Token"] == settings.internal_api_token
    assert "Authorization" not in request.headers
    assert request.extensions["timeout"] == TEN_SECONDS_EVERY_PHASE


# INTEG-HOOK-27 names a 10 second bound on every secrets call; httpx records the
# per-request timeout on the request, one value per phase.
TEN_SECONDS_EVERY_PHASE = {"connect": 10.0, "read": 10.0, "write": 10.0, "pool": 10.0}


async def test_every_secrets_call_takes_its_timeout_from_secrets_timeout_seconds(wire, monkeypatch):
    """Issue #1346: SECRETS_TIMEOUT_SECONDS (default 10, INTEG-HOOK-27's bound)
    bounds every phase of the read, the store, and the delete."""
    assert type(settings).model_fields["secrets_timeout_seconds"].default == 10.0
    monkeypatch.setattr(settings, "secrets_timeout_seconds", 2.5)
    key_id = uuid.uuid4()
    answers = {
        "GET": httpx.Response(
            200, json={"name": f"webhook-signing-key-{SUBSCRIPTION_ID}", "data": {"hmac_key": KEY}}
        ),
        "POST": httpx.Response(201, json={"id": str(key_id)}),
        "DELETE": httpx.Response(204),
    }
    wire["handler"] = lambda r: answers[r.method]

    assert await fetch_signing_key(key_id, SUBSCRIPTION_ID) == KEY
    assert await store_signing_key(SUBSCRIPTION_ID, KEY) == key_id
    await delete_signing_key(key_id)

    assert [r.method for r in wire["requests"]] == ["GET", "POST", "DELETE"]
    assert [r.extensions["timeout"] for r in wire["requests"]] == [
        dict.fromkeys(("connect", "read", "write", "pool"), 2.5)
    ] * 3


def _raise_connect(request):
    raise httpx.ConnectError("connection refused", request=request)


def _raise_timeout(request):
    raise httpx.ReadTimeout("timed out", request=request)


def _answer(code, body=None, raw=None):
    if raw is not None:
        return lambda r: httpx.Response(code, content=raw)
    return lambda r: httpx.Response(code, json=body if body is not None else {})


def _value_body(data, name=f"webhook-signing-key-{SUBSCRIPTION_ID}"):
    return {"id": str(uuid.uuid4()), "name": name, "data": data}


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
    (
        "200-no-data",
        _answer(200, {"id": "x", "name": f"webhook-signing-key-{SUBSCRIPTION_ID}"}),
        SigningKeyMissing,
        "no usable value",
    ),
    (
        "200-another-subscriptions-key",
        _answer(
            200, _value_body({"hmac_key": KEY}, name=f"webhook-signing-key-{uuid.UUID(int=7)}")
        ),
        SigningKeyMissing,
        "name mismatch",
    ),
    (
        "200-unrelated-secret",
        _answer(200, _value_body({"hmac_key": KEY}, name="lab-hypervisor")),
        SigningKeyMissing,
        "name mismatch",
    ),
    (
        "200-no-name",
        _answer(200, {"id": "x", "data": {"hmac_key": KEY}}),
        SigningKeyMissing,
        "name mismatch",
    ),
    (
        "200-name-not-text",
        _answer(200, _value_body({"hmac_key": KEY}, name=None)),
        SigningKeyMissing,
        "name mismatch",
    ),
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
        await fetch_signing_key(uuid.uuid4(), SUBSCRIPTION_ID)
    exc = caught.value
    assert type(exc) is expected
    assert exc.reason == reason
    assert KEY not in str(exc)
    assert exc.__cause__ is None
    assert exc.__context__ is None


async def test_fetch_without_a_key_id_is_missing_and_sends_nothing(wire):
    wire["handler"] = _answer(200, _value_body({"hmac_key": KEY}))
    with pytest.raises(SigningKeyMissing) as caught:
        await fetch_signing_key(None, SUBSCRIPTION_ID)
    assert caught.value.reason == "no key id"
    assert wire["requests"] == []


async def test_fetch_without_an_internal_token_is_unavailable_and_sends_nothing(wire, monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", "")
    wire["handler"] = _answer(200, _value_body({"hmac_key": KEY}))
    with pytest.raises(SigningKeyUnavailable) as caught:
        await fetch_signing_key(uuid.uuid4(), SUBSCRIPTION_ID)
    assert caught.value.reason == "internal token not configured"
    assert caught.value.__context__ is None
    assert wire["requests"] == []


async def test_store_posts_the_key_over_the_internal_route_as_a_managed_secret(wire):
    """Issue #1650: the key is stored through `POST /internal/secrets` with the
    internal token and `managed_by` `integration`; no admin token is sent."""
    subscription_id = uuid.uuid4()
    key_id = uuid.uuid4()
    wire["handler"] = _answer(201, {"id": str(key_id), "name": "n"})

    assert await store_signing_key(subscription_id, KEY) == key_id

    [request] = wire["requests"]
    assert request.method == "POST"
    assert str(request.url) == f"{settings.secrets_service_url}/internal/secrets"
    assert request.headers["X-Internal-Token"] == settings.internal_api_token
    assert "Authorization" not in request.headers
    assert request.extensions["timeout"] == TEN_SECONDS_EVERY_PHASE
    body = json.loads(request.content)
    assert body == {
        "name": f"webhook-signing-key-{subscription_id}",
        "type": "token",
        "description": (
            f"HMAC signing key of webhook subscription {subscription_id}, managed by the "
            "integration service; removed when the subscription is deleted"
        ),
        "data": {"hmac_key": KEY},
        "managed_by": "integration",
    }


async def test_store_without_an_internal_token_stores_nothing_and_sends_nothing(wire, monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", "")
    wire["handler"] = _answer(201, {"id": str(uuid.uuid4())})
    with pytest.raises(SigningKeyStoreError) as caught:
        await store_signing_key(uuid.uuid4(), KEY)
    assert caught.value.reason == "internal token not configured"
    assert caught.value.__context__ is None
    assert wire["requests"] == []


STORE_FAILURES = [
    ("connect-error", _raise_connect, "unreachable, ConnectError"),
    ("timeout", _raise_timeout, "unreachable, ReadTimeout"),
    ("200-not-created", _answer(200, {"id": str(uuid.UUID(int=1))}), "HTTP 200"),
    ("403", _answer(403), "HTTP 403"),
    ("409-name-taken", _answer(409), "HTTP 409"),
    # A secrets service without the internal create (an older release) answers the
    # framework's 404; so does a wrong path. Neither stores anything.
    ("404-bare", lambda r: httpx.Response(404), "HTTP 404"),
    ("404-framework", _answer(404, {"detail": "Not Found"}), "HTTP 404"),
    ("404-secret-not-found", _answer(404, {"detail": "Secret not found"}), "HTTP 404"),
    ("422", _answer(422), "HTTP 422"),
    ("503", _answer(503), "HTTP 503"),
    ("201-not-json", _answer(201, raw=b"oops"), "not_json"),
    ("201-list", _answer(201, []), "wrong_type"),
    ("201-no-id", _answer(201, {"name": "n"}), "no usable id"),
    ("201-bad-id", _answer(201, {"id": "not-a-uuid"}), "no usable id"),
    ("201-id-a-number", _answer(201, {"id": int("1" * 32)}), "no usable id"),
]


@pytest.mark.parametrize(
    ("handler", "reason"),
    [case[1:] for case in STORE_FAILURES],
    ids=[case[0] for case in STORE_FAILURES],
)
async def test_store_refuses_every_answer_but_a_201_with_an_id(wire, handler, reason):
    wire["handler"] = handler
    with pytest.raises(SigningKeyStoreError) as caught:
        await store_signing_key(uuid.uuid4(), KEY)
    assert caught.value.reason == reason
    assert KEY not in str(caught.value)
    # The transport error's request carries the key: it must not ride along.
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


@pytest.mark.parametrize(
    "handler",
    [lambda r: httpx.Response(204), _answer(404, {"detail": "Secret not found"})],
    ids=["204", "404-secret-not-found"],
)
async def test_delete_sends_the_internal_token_as_the_manager_and_accepts_204_and_404(
    wire, handler
):
    """A 204, or the secrets service's own 404 for an unknown id (OPS-SECRET-23):
    the key is gone either way."""
    key_id = uuid.uuid4()
    wire["handler"] = handler
    await delete_signing_key(key_id)
    [request] = wire["requests"]
    assert request.method == "DELETE"
    assert str(request.url) == (
        f"{settings.secrets_service_url}/internal/secrets/{key_id}?managed_by=integration"
    )
    assert request.headers["X-Internal-Token"] == settings.internal_api_token
    assert "Authorization" not in request.headers
    assert request.extensions["timeout"] == TEN_SECONDS_EVERY_PHASE


def test_the_not_found_detail_is_the_one_the_secrets_internal_delete_answers():
    """`SECRET_NOT_FOUND_DETAIL` is read from the secrets service's source (its code
    is not importable here): the detail of the 404 its internal delete raises."""
    source = (
        Path(__file__).resolve().parents[3]
        / "services"
        / "secrets"
        / "app"
        / "routers"
        / "internal.py"
    ).read_text()
    [delete] = [
        node
        for node in ast.parse(source).body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "internal_delete_managed"
    ]
    details = set()
    for call in ast.walk(delete):
        if not (isinstance(call, ast.Call) and getattr(call.func, "id", None) == "HTTPException"):
            continue
        keywords = {k.arg: k.value for k in call.keywords}
        if ast.literal_eval(keywords["status_code"]) == 404:
            details.add(ast.literal_eval(keywords["detail"]))
    assert details == {signing_keys.SECRET_NOT_FOUND_DETAIL} == {"Secret not found"}


async def test_delete_without_an_internal_token_removes_nothing_and_sends_nothing(
    wire, monkeypatch
):
    monkeypatch.setattr(settings, "internal_api_token", "")
    wire["handler"] = lambda r: httpx.Response(204)
    with pytest.raises(SigningKeyStoreError) as caught:
        await delete_signing_key(uuid.uuid4())
    assert type(caught.value) is SigningKeyStoreError
    assert caught.value.reason == "internal token not configured"
    assert wire["requests"] == []


NOT_MANAGED_HERE = "HTTP 409, not managed here"
NOT_THE_NOT_FOUND = "HTTP 404, not the secrets not-found answer"
DELETE_FAILURES = [
    # Only the secrets service's own not-found answer means the key is gone; a
    # secrets service without the internal delete (an older release) answers the
    # framework's 404, and that must not delete the subscription.
    ("404-bare", lambda r: httpx.Response(404), SigningKeyStoreError, NOT_THE_NOT_FOUND),
    (
        "404-framework",
        _answer(404, {"detail": "Not Found"}),
        SigningKeyStoreError,
        NOT_THE_NOT_FOUND,
    ),
    (
        "404-not-json",
        _answer(404, raw=b"Secret not found"),
        SigningKeyStoreError,
        NOT_THE_NOT_FOUND,
    ),
    ("404-empty-object", _answer(404, {}), SigningKeyStoreError, NOT_THE_NOT_FOUND),
    (
        "404-detail-in-a-list",
        _answer(404, {"detail": ["Secret not found"]}),
        SigningKeyStoreError,
        NOT_THE_NOT_FOUND,
    ),
    ("404-list", _answer(404, ["Secret not found"]), SigningKeyStoreError, NOT_THE_NOT_FOUND),
    ("connect-error", _raise_connect, SigningKeyStoreError, "unreachable, ConnectError"),
    ("200", _answer(200), SigningKeyStoreError, "HTTP 200"),
    ("401", _answer(401), SigningKeyStoreError, "HTTP 401"),
    ("403", _answer(403), SigningKeyStoreError, "HTTP 403"),
    ("422", _answer(422), SigningKeyStoreError, "HTTP 422"),
    (
        "409-in-use",
        _answer(409, {"detail": {"error": "secret_in_use", "hypervisor_names": [KEY]}}),
        SigningKeyInUse,
        "HTTP 409",
    ),
    (
        "409-not-managed-here",
        _answer(409, {"detail": "This secret is not managed by the calling service"}),
        SigningKeyStoreError,
        NOT_MANAGED_HERE,
    ),
    (
        "409-other-error-code",
        _answer(409, {"detail": {"error": "something_else"}}),
        SigningKeyStoreError,
        NOT_MANAGED_HERE,
    ),
    ("409-not-json", _answer(409, raw=b"<html>"), SigningKeyStoreError, NOT_MANAGED_HERE),
    ("409-list", _answer(409, ["secret_in_use"]), SigningKeyStoreError, NOT_MANAGED_HERE),
    (
        "409-detail-is-the-bare-code",
        _answer(409, {"detail": "secret_in_use"}),
        SigningKeyStoreError,
        NOT_MANAGED_HERE,
    ),
    ("500", _answer(500), SigningKeyStoreError, "HTTP 500"),
    ("503-inventory-guard", _answer(503), SigningKeyStoreError, "HTTP 503"),
]


@pytest.mark.parametrize(
    ("handler", "expected", "reason"),
    [case[1:] for case in DELETE_FAILURES],
    ids=[case[0] for case in DELETE_FAILURES],
)
async def test_delete_refuses_every_other_answer(wire, handler, expected, reason):
    wire["handler"] = handler
    with pytest.raises(SigningKeyStoreError) as caught:
        await delete_signing_key(uuid.uuid4())
    assert type(caught.value) is expected
    assert caught.value.reason == reason
    assert KEY not in str(caught.value)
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
    assert (method, path) == ("POST", "/internal/secrets")
    # Issue #1650: the internal token, never the admin's own.
    assert auth.token == settings.internal_api_token
    assert token not in repr(auth)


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
    [
        {"down": "POST"},
        {"answer": 503},
        {"answer": 403},
        {"answer": 500},
        {"answer": 404, "raw": b'{"detail": "Not Found"}'},
    ],
    ids=["unreachable", "503", "403", "500", "404-no-internal-create"],
)
async def test_registration_is_503_and_stores_nothing_when_the_key_cannot_be_stored(
    session_factory, fake_secrets, caplog, failure
):
    if "down" in failure:
        fake_secrets.down.add("POST")
    else:
        fake_secrets.answer["POST"] = (failure["answer"], failure.get("raw"))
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


class _NoRow:
    def first(self):
        return None


class _FailingCommit:
    """A session whose commit raises, as a database lost between the key store and
    the row insert would. Read again after the rollback, the row is not there,
    unless `read_fails` makes that read raise too."""

    def __init__(self, read_fails: bool = False):
        self.added = []
        self.rolled_back = False
        self.read_fails = read_fails
        self.reads = 0

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        raise RuntimeError("database went away")

    async def rollback(self):
        self.rolled_back = True

    async def execute(self, statement):
        self.reads += 1
        if self.read_fails:
            raise ConnectionResetError("still away")
        return _NoRow()


async def test_a_row_that_cannot_be_written_removes_the_stored_key(fake_secrets):
    db = _FailingCommit()
    body = WebhookCreate(
        target_url="https://recv.example/hook", event_types=["reservation.created"], secret=KEY
    )
    with pytest.raises(RuntimeError, match="database went away"):
        await webhooks_mod.create_webhook(body, {"sub": "x", "role": "admin"}, db)

    assert db.rolled_back
    assert db.reads == 1
    assert fake_secrets.data == {}
    assert [(m, p.split("/")[1]) for m, p, _ in fake_secrets.calls] == [
        ("POST", "internal"),
        ("DELETE", "internal"),
    ]
    assert fake_secrets.calls[1][2].token == settings.internal_api_token
    assert fake_secrets.params[1] == {"managed_by": "integration"}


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
        await webhooks_mod.create_webhook(body, {"sub": "x", "role": "admin"}, db)

    [record] = [r for r in caplog.records if r.name == "app.routers.webhooks"]
    subscription_id = db.added[0].id
    [key_id] = fake_secrets.data
    assert db.added[0].signing_key_id == key_id
    assert record.action == "webhook_signing_key_orphaned"
    assert record.webhook_id == str(subscription_id)
    assert record.getMessage() == (
        "Webhook registration failed after its signing key was stored, and the key could "
        "not be removed (unreachable, ConnectError); remove it with DELETE "
        f"/internal/secrets/{key_id}?managed_by=integration and the internal token (the "
        f"secret named webhook-signing-key-{subscription_id}); docs/TROUBLESHOOTING.md, "
        "log action webhook_signing_key_orphaned, has the command"
    )
    assert KEY not in JSONFormatter("integration").format(record)


def _registration_body() -> WebhookCreate:
    return WebhookCreate(
        target_url="https://recv.example/hook", event_types=["reservation.created"], secret=KEY
    )


async def test_a_failed_insert_whose_outcome_cannot_be_read_keeps_the_key(fake_secrets, caplog):
    """The commit raised and the row cannot be read again: whether the row was
    written is unknown, so the key is kept (deleting the key of a written row
    would break its deliveries) and the leftover is logged by name."""
    caplog.set_level(logging.ERROR, logger="app.routers.webhooks")
    db = _FailingCommit(read_fails=True)
    with pytest.raises(RuntimeError, match="database went away"):
        await webhooks_mod.create_webhook(_registration_body(), {"sub": "x", "role": "admin"}, db)

    subscription_id = db.added[0].id
    assert [m for m, _, _ in fake_secrets.calls] == ["POST"]
    assert list(fake_secrets.data.values()) == [{"hmac_key": KEY}]
    [key_id] = fake_secrets.data
    [record] = [r for r in caplog.records if r.name == "app.routers.webhooks"]
    assert record.action == "webhook_signing_key_orphaned"
    assert record.webhook_id == str(subscription_id)
    assert record.getMessage() == (
        "Webhook registration failed after its signing key was stored, and whether the "
        "subscription was written could not be read (ConnectionResetError); the key is "
        f"kept. If no subscription {subscription_id} exists, remove the key with DELETE "
        f"/internal/secrets/{key_id}?managed_by=integration and the internal token (the "
        f"secret named webhook-signing-key-{subscription_id}); docs/TROUBLESHOOTING.md, "
        "log action webhook_signing_key_orphaned, has the command"
    )
    assert KEY not in JSONFormatter("integration").format(record)


async def test_a_commit_that_wrote_the_row_and_then_raised_keeps_the_key(
    session_factory, fake_secrets, caplog
):
    """The connection is lost after the server committed: the commit raises, yet
    the row exists. The row is read again, found, and its key is kept."""
    caplog.set_level(logging.WARNING, logger="app.routers.webhooks")
    async with session_factory() as db:
        real_commit = db.commit

        async def _commit_then_lose_the_answer():
            await real_commit()
            raise ConnectionResetError("lost after commit")

        db.commit = _commit_then_lose_the_answer
        with pytest.raises(ConnectionResetError):
            await webhooks_mod.create_webhook(
                _registration_body(), {"sub": "x", "role": "admin"}, db
            )

    [sub] = await _subscriptions(session_factory)
    assert fake_secrets.data == {sub.signing_key_id: {"hmac_key": KEY}}
    assert [m for m, _, _ in fake_secrets.calls] == ["POST"]
    [record] = [r for r in caplog.records if r.name == "app.routers.webhooks"]
    assert record.action == "webhook_signing_key_kept"
    assert record.webhook_id == str(sub.id)


class _HangingCommit(_FailingCommit):
    """A session whose commit never finishes, so the test can cancel the request
    while it runs."""

    def __init__(self):
        super().__init__()
        self.committing = asyncio.Event()

    async def commit(self):
        self.committing.set()
        await asyncio.Event().wait()


async def test_a_request_cancelled_at_the_commit_still_removes_the_stored_key(
    fake_secrets, monkeypatch
):
    """CancelledError is not an Exception. A registration cancelled while its row
    is committed still removes the stored key, even when a second cancellation
    arrives while the removal is in flight, and then the cancellation propagates."""
    deleting = asyncio.Event()
    release = asyncio.Event()

    async def _slow_delete(*args, **kwargs):
        if args[1] == "DELETE":
            deleting.set()
            await release.wait()
        return await fake_secrets(*args, **kwargs)

    monkeypatch.setattr(signing_keys, "call_service", _slow_delete)
    db = _HangingCommit()
    task = asyncio.create_task(
        webhooks_mod.create_webhook(_registration_body(), {"sub": "x", "role": "admin"}, db)
    )
    await asyncio.wait_for(db.committing.wait(), timeout=5)
    task.cancel()
    await asyncio.wait_for(deleting.wait(), timeout=5)
    task.cancel()
    release.set()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert db.rolled_back
    assert fake_secrets.data == {}
    assert [m for m, _, _ in fake_secrets.calls] == ["POST", "DELETE"]


async def test_a_cancellation_during_the_cleanup_of_a_failed_insert_finishes_it_and_propagates(
    fake_secrets, monkeypatch
):
    """The commit raised an ordinary error and the request is cancelled while the
    stored key is being removed: the removal still finishes, and the cancellation,
    not the commit's error, is what the caller sees."""
    deleting = asyncio.Event()
    release = asyncio.Event()

    async def _slow_delete(*args, **kwargs):
        if args[1] == "DELETE":
            deleting.set()
            await release.wait()
        return await fake_secrets(*args, **kwargs)

    monkeypatch.setattr(signing_keys, "call_service", _slow_delete)
    task = asyncio.create_task(
        webhooks_mod.create_webhook(
            _registration_body(), {"sub": "x", "role": "admin"}, _FailingCommit()
        )
    )
    await asyncio.wait_for(deleting.wait(), timeout=5)
    task.cancel()
    release.set()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert fake_secrets.data == {}
    assert [m for m, _, _ in fake_secrets.calls] == ["POST", "DELETE"]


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
    assert (method, path) == ("DELETE", f"/internal/secrets/{sub.signing_key_id}")
    assert auth.token == settings.internal_api_token
    assert fake_secrets.params[-1] == {"managed_by": "integration"}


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
    [
        {"down": "DELETE"},
        {"answer": 503},
        {"answer": 500},
        {"answer": 401},
        {"answer": 403},
        # A secrets service without the internal delete (an older release): its
        # framework 404 is not "the key is gone", so the subscription is kept.
        {"answer": 404, "raw": b'{"detail": "Not Found"}'},
    ],
    ids=["unreachable", "503", "500", "401", "403", "404-no-internal-delete"],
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
            fake_secrets.answer["DELETE"] = (failure["answer"], failure.get("raw"))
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


async def test_delete_of_a_key_in_use_is_409_and_deletes_nothing(
    session_factory, fake_secrets, caplog
):
    """The secrets service refuses to delete a secret a hypervisor references
    (OPS-SECRET-13). That is not an outage, so it is not 503: the answer is 409
    with fixed wording (never the upstream detail), nothing is deleted, and the
    subscription is deleted once the key is released."""
    token = _admin_token()
    async with _client(session_factory) as c:
        created = (await _register(c, token, secret=KEY)).json()
        [sub] = await _subscriptions(session_factory)
        fake_secrets.in_use.add(sub.signing_key_id)
        stored = dict(fake_secrets.data)
        caplog.set_level(logging.WARNING, logger="app.routers.webhooks")
        refused = await c.delete(
            f"/webhooks/{created['id']}", headers={"Authorization": f"Bearer {token}"}
        )
        still = await c.get(
            f"/webhooks/{created['id']}", headers={"Authorization": f"Bearer {token}"}
        )
        fake_secrets.in_use.clear()
        deleted = await c.delete(
            f"/webhooks/{created['id']}", headers={"Authorization": f"Bearer {token}"}
        )
    assert refused.status_code == 409
    assert refused.json() == {"detail": IN_USE}
    assert still.status_code == 200
    assert fake_secrets.data == {}
    assert stored == {sub.signing_key_id: {"hmac_key": KEY}}
    [record] = [r for r in caplog.records if r.name == "app.routers.webhooks"]
    assert record.action == "webhook_signing_key_in_use"
    assert record.webhook_id == created["id"]
    assert deleted.status_code == 204
    assert await _subscriptions(session_factory) == []


def _upstream_text_in_logs(records: list[logging.LogRecord], marks: list[str]) -> list[str]:
    """Every mark found in a captured record as the service's JSON formatter writes
    it: the message, every extra field, and the formatted text of any exception,
    its chained causes included."""
    formatter = JSONFormatter("integration")
    found = []
    for record in records:
        logged = formatter.format(record)
        found.extend(f"{record.name}: {mark}" for mark in marks if mark in logged)
    return found


@pytest.mark.parametrize(
    "hypervisors",
    [
        pytest.param([("hv-id-1788-a", "pve-name-1788-a")], id="one-hypervisor"),
        pytest.param(
            [
                ("hv-id-1788-a", "pve-name-1788-a"),
                ("hv-id-1788-b", "lab-name-1788-b"),
                ("hv-id-1788-c", "lab-name-1788-c"),
            ],
            id="several",
        ),
    ],
)
async def test_the_in_use_refusal_says_a_hypervisor_holds_the_key_for_every_count(
    session_factory, fake_secrets, caplog, hypervisors
):
    """Issue #1788: a hypervisor is the only holder the secrets service's reference
    check can report (OPS-SECRET-13), so the 409 says a hypervisor holds the key and
    gives the step that releases it, in the same words whether one hypervisor or
    several hold it. The hypervisor ids and names the upstream detail carries reach
    neither the answer nor any log record of any logger, exception text included."""
    token = _admin_token()
    fake_secrets.in_use_hypervisors = hypervisors
    caplog.set_level(logging.DEBUG)
    async with _client(session_factory) as c:
        created = (await _register(c, token, secret=KEY)).json()
        [sub] = await _subscriptions(session_factory)
        fake_secrets.in_use.add(sub.signing_key_id)
        refused = await c.delete(
            f"/webhooks/{created['id']}", headers={"Authorization": f"Bearer {token}"}
        )
    assert refused.status_code == 409
    assert refused.json() == {"detail": IN_USE}
    [record] = [r for r in caplog.records if r.name == "app.routers.webhooks"]
    assert record.action == "webhook_signing_key_in_use"
    assert record.getMessage() == (
        "Webhook delete refused: the signing key is the credential of a hypervisor"
    )
    marks = [text for pair in hypervisors for text in pair]
    assert [mark for mark in marks if mark in refused.text] == []
    assert _upstream_text_in_logs(caplog.records, marks) == []


UPSTREAM_MARK = "upstream-text-1788"


def _raise_transport_error_carrying_the_mark(fake):
    """The secrets service's DELETE never answers, with the mark in the error."""

    async def _call(*args, **kwargs):
        if args[1] == "DELETE":
            request = httpx.Request("DELETE", f"{args[0]}{args[2]}")
            raise httpx.ConnectError(f"refused, {UPSTREAM_MARK}", request=request)
        return await fake(*args, **kwargs)

    return _call


def _body_with_the_mark(status: int):
    raw = json.dumps({"detail": f"{UPSTREAM_MARK}"}).encode()
    return lambda f, m: f.answer.__setitem__("DELETE", (status, raw))


# (id, arrange(fake, monkeypatch)): every way the secrets service's DELETE can end in
# the 503 of INTEG-HOOK-25 while carrying text of its own.
UPSTREAM_TEXT_REFUSALS = [
    ("200", _body_with_the_mark(200)),
    ("401", _body_with_the_mark(401)),
    ("403", _body_with_the_mark(403)),
    ("404-not-the-secrets-answer", _body_with_the_mark(404)),
    ("409-not-in-use", _body_with_the_mark(409)),
    (
        "409-other-error-code",
        lambda f, m: f.answer.__setitem__(
            "DELETE", (409, json.dumps({"detail": {"error": UPSTREAM_MARK}}).encode())
        ),
    ),
    ("422", _body_with_the_mark(422)),
    ("500", _body_with_the_mark(500)),
    ("503", _body_with_the_mark(503)),
    (
        "transport-error",
        lambda f, m: m.setattr(
            signing_keys, "call_service", _raise_transport_error_carrying_the_mark(f)
        ),
    ),
]


@pytest.mark.parametrize(
    "arrange",
    [case[1] for case in UPSTREAM_TEXT_REFUSALS],
    ids=[case[0] for case in UPSTREAM_TEXT_REFUSALS],
)
async def test_no_secrets_service_text_reaches_the_503_or_any_log_record(
    session_factory, fake_secrets, caplog, monkeypatch, arrange
):
    """Issue #1788: the other refusals the delete relays from the secrets service
    (the 503 of INTEG-HOOK-25) carry only a fixed reason; text of the secrets
    service's own, in a body or a transport error, reaches neither the answer nor
    any log record of any logger, exception text included."""
    token = _admin_token()
    caplog.set_level(logging.DEBUG)
    async with _client(session_factory) as c:
        created = (await _register(c, token, secret=KEY)).json()
        arrange(fake_secrets, monkeypatch)
        refused = await c.delete(
            f"/webhooks/{created['id']}", headers={"Authorization": f"Bearer {token}"}
        )
    assert refused.status_code == 503
    assert refused.json() == {"detail": UNAVAILABLE}
    [record] = [r for r in caplog.records if r.name == "app.routers.webhooks"]
    assert record.action == "webhook_signing_key_delete_failed"
    assert _upstream_text_in_logs(caplog.records, [UPSTREAM_MARK]) == []


async def test_delete_of_a_key_not_managed_here_is_503_and_deletes_nothing(
    session_factory, fake_secrets, caplog
):
    """Issue #1650: the secrets service removes a secret only for the service that
    manages it. A key id that names a secret not managed by integration is refused
    there with a 409 that is not `secret_in_use`; that is not a hypervisor
    reference, so the answer is the 503 of INTEG-HOOK-25 and both rows are kept."""
    token = _admin_token()
    async with _client(session_factory) as c:
        created = (await _register(c, token, secret=KEY)).json()
        [sub] = await _subscriptions(session_factory)
        fake_secrets.unmanaged.add(sub.signing_key_id)
        caplog.set_level(logging.WARNING, logger="app.routers.webhooks")
        refused = await c.delete(
            f"/webhooks/{created['id']}", headers={"Authorization": f"Bearer {token}"}
        )
    assert refused.status_code == 503
    assert refused.json() == {"detail": UNAVAILABLE}
    assert [s.id for s in await _subscriptions(session_factory)] == [sub.id]
    assert fake_secrets.data == {sub.signing_key_id: {"hmac_key": KEY}}
    [record] = [r for r in caplog.records if r.name == "app.routers.webhooks"]
    assert record.action == "webhook_signing_key_delete_failed"

    # The recovery: an admin deletes the unmanaged secret through the secrets
    # service's admin delete, and the webhook delete then reads the secrets
    # service's not-found answer as "already removed".
    fake_secrets.data.pop(sub.signing_key_id)
    async with _client(session_factory) as c:
        deleted = await c.delete(
            f"/webhooks/{created['id']}", headers={"Authorization": f"Bearer {token}"}
        )
    assert deleted.status_code == 204
    assert await _subscriptions(session_factory) == []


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
        resp = await webhooks_mod.delete_webhook(sub.id, {"role": "admin"}, db)
    assert resp.status_code == 204
    assert fake_secrets.calls == []
    assert await _subscriptions(session_factory) == []


async def test_delete_direct_503_raises_with_the_fixed_detail(session_factory, fake_secrets):
    target = await _keyed_target(session_factory, fake_secrets, KEY)
    fake_secrets.answer["DELETE"] = (503, None)
    async with session_factory() as db:
        with pytest.raises(HTTPException) as caught:
            await webhooks_mod.delete_webhook(target.id, {"role": "admin"}, db)
    assert caught.value.status_code == 503
    assert caught.value.detail == UNAVAILABLE


# --- a delete that does not finish (issue #1771) ----------------------------------
#
# The invariant: whatever happens to a delete (the secrets service removes the key,
# refuses, answers 5xx, times out, or drops the connection after the request went
# out; a commit fails; the request is cancelled), the subscription afterwards is
# either gone with its key, or still there with its key, or still there marked
# `delete_pending`, receiving no event, whether or not its key survived. Never a
# subscription that receives events while its key is gone; and deleting it again
# always finishes the delete once the secrets service answers.
#
# Failure points of DELETE /webhooks/{id} for a row with a key:
#
# | Point                                          | Answer | Row          | Key  |
# |------------------------------------------------|--------|--------------|------|
# | 204, or 404 `Secret not found`                 | 204    | gone         | gone |
# | 409 `secret_in_use`                            | 409    | kept, marked | kept |
# | any other 4xx, or unreachable before sending   | 503    | kept, marked | kept |
# | 5xx before the secrets service acted           | 503    | kept, marked | kept |
# | 5xx, timeout, or lost answer after the removal | 503    | kept, marked | gone |
# | the mark's commit fails                        | raises | kept, live   | kept |
# | the row's commit fails after the key went      | raises | kept, marked | gone |
# | the request is cancelled after the key went    | cancel | kept, marked | gone |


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


DELETE_PENDING = (
    "A delete of this subscription has not finished, so its signing key may be gone; "
    "delete it again"
)


def _after_the_secrets_service_acts(fake, outcome):
    """A call_service whose DELETE reaches the in-memory secrets service (which
    removes the key) and whose answer is then replaced by `outcome`: a status code
    answered instead of the 204, or an httpx exception class raised as if the
    answer never arrived."""

    async def _call(*args, **kwargs):
        resp = await fake(*args, **kwargs)
        if args[1] != "DELETE":
            return resp
        request = httpx.Request("DELETE", f"{args[0]}{args[2]}")
        if isinstance(outcome, int):
            return httpx.Response(outcome, json={"detail": "upstream text"}, request=request)
        raise outcome("answer lost", request=request)

    return _call


def _secrets_never_reached(fake):
    """The in-memory secrets service's DELETE raises ConnectError: nothing is sent."""
    fake.down.add("DELETE")


# (id, arrange(fake, monkeypatch, key_id), answer status, answer detail, key kept)
UNFINISHED_DELETES = [
    ("409-secret-in-use", lambda f, m, k: f.in_use.add(k), 409, IN_USE, True),
    ("409-not-managed-here", lambda f, m, k: f.unmanaged.add(k), 503, UNAVAILABLE, True),
    ("401", lambda f, m, k: f.answer.__setitem__("DELETE", (401, None)), 503, UNAVAILABLE, True),
    ("403", lambda f, m, k: f.answer.__setitem__("DELETE", (403, None)), 503, UNAVAILABLE, True),
    (
        "404-not-the-secrets-answer",
        lambda f, m, k: f.answer.__setitem__("DELETE", (404, b'{"detail": "Not Found"}')),
        503,
        UNAVAILABLE,
        True,
    ),
    (
        "500-before-acting",
        lambda f, m, k: f.answer.__setitem__("DELETE", (500, None)),
        503,
        UNAVAILABLE,
        True,
    ),
    (
        "unreachable-before-sending",
        lambda f, m, k: _secrets_never_reached(f),
        503,
        UNAVAILABLE,
        True,
    ),
    (
        "500-after-removing",
        lambda f, m, k: m.setattr(
            signing_keys, "call_service", _after_the_secrets_service_acts(f, 500)
        ),
        503,
        UNAVAILABLE,
        False,
    ),
    (
        "503-after-removing",
        lambda f, m, k: m.setattr(
            signing_keys, "call_service", _after_the_secrets_service_acts(f, 503)
        ),
        503,
        UNAVAILABLE,
        False,
    ),
    (
        "timeout-after-removing",
        lambda f, m, k: m.setattr(
            signing_keys, "call_service", _after_the_secrets_service_acts(f, httpx.ReadTimeout)
        ),
        503,
        UNAVAILABLE,
        False,
    ),
    (
        "connection-dropped-after-removing",
        lambda f, m, k: m.setattr(
            signing_keys,
            "call_service",
            _after_the_secrets_service_acts(f, httpx.RemoteProtocolError),
        ),
        503,
        UNAVAILABLE,
        False,
    ),
]


def _heal(fake, monkeypatch):
    """The secrets service answers normally again (and whatever held the key was
    released)."""
    fake.down.clear()
    fake.answer.clear()
    fake.in_use.clear()
    fake.unmanaged.clear()
    monkeypatch.setattr(signing_keys, "call_service", fake)


async def _event(session_factory, event_id: str) -> _Msg:
    msg = _Msg(json.dumps({"event": "reservation.created", "event_id": event_id}).encode())
    assert (
        await nats_consumer.process_message(msg, _Js(), nats_consumer.handle_event, session_factory)
        == "ack"
    )
    return msg


# Every unfinished-delete case runs from a subscription that was active and from one
# that was paused: the mark, and the refused resume, must hold for both. A paused row
# left unmarked by a lost answer would be keyless and resumable, and a resume of it
# would make it live without a key.
WAS_ACTIVE = pytest.mark.parametrize("was_active", [True, False], ids=["active", "paused"])


async def _resume_is_refused_and_changes_nothing(session_factory, subscription_id, was_active):
    """A resume of the marked row answers 409 and leaves the row as it was in the
    database: still marked, and still paused when it was paused."""
    async with session_factory() as db:
        with pytest.raises(HTTPException) as caught:
            await webhooks_mod.update_webhook(
                subscription_id, WebhookUpdate(is_active=True), {"role": "admin"}, db
            )
    assert (caught.value.status_code, caught.value.detail) == (409, DELETE_PENDING)
    async with session_factory() as s:
        row = await s.get(WebhookSubscription, subscription_id)
    assert (row.is_active, row.delete_pending) == (was_active, True)


@WAS_ACTIVE
@pytest.mark.parametrize(
    ("arrange", "status", "detail", "key_kept"),
    [case[1:] for case in UNFINISHED_DELETES],
    ids=[case[0] for case in UNFINISHED_DELETES],
)
async def test_an_unfinished_delete_leaves_the_row_marked_and_unsent_and_a_second_one_finishes(
    session_factory,
    fake_secrets,
    monkeypatch,
    caplog,
    arrange,
    status,
    detail,
    key_kept,
    was_active,
):
    posts = _install_fake_post(monkeypatch)
    token = _admin_token()
    headers = {"Authorization": f"Bearer {token}"}
    async with _client(session_factory) as c:
        created = (await _register(c, token, secret=KEY)).json()
        assert created["delete_pending"] is False
        if not was_active:
            paused = await c.patch(
                f"/webhooks/{created['id']}", json={"is_active": False}, headers=headers
            )
            assert (paused.status_code, paused.json()["is_active"]) == (200, False)
        [sub] = await _subscriptions(session_factory)
        arrange(fake_secrets, monkeypatch, sub.signing_key_id)
        caplog.set_level(logging.DEBUG)

        refused = await c.delete(f"/webhooks/{sub.id}", headers=headers)
        key_after = sub.signing_key_id in fake_secrets.data
        listed = await c.get("/webhooks", headers=headers)
        single = await c.get(f"/webhooks/{sub.id}", headers=headers)
        resumed = await c.patch(f"/webhooks/{sub.id}", json={"is_active": True}, headers=headers)
        async with session_factory() as s:
            after_resume = await s.get(WebhookSubscription, sub.id)
        fake_secrets.calls.clear()
        await _event(session_factory, "evt-after-the-refused-delete")
        secrets_calls_for_the_event = list(fake_secrets.calls)

        _heal(fake_secrets, monkeypatch)
        finished = await c.delete(f"/webhooks/{sub.id}", headers=headers)
        again = await c.delete(f"/webhooks/{sub.id}", headers=headers)

    assert (refused.status_code, refused.json()) == (status, {"detail": detail})
    # The row is kept, active or paused as the admin left it, and marked; the list
    # and the single read say so.
    [row] = listed.json()
    assert (row["id"], row["is_active"], row["delete_pending"]) == (str(sub.id), was_active, True)
    assert single.status_code == 200
    assert (single.json()["is_active"], single.json()["delete_pending"]) == (was_active, True)
    # The key survived exactly when the secrets service did not act on the request.
    assert key_after is key_kept
    # A resume cannot make it live again while its key may be gone, and the refusal
    # changes nothing in the database: a paused row stays paused.
    assert (resumed.status_code, resumed.json()) == (409, {"detail": DELETE_PENDING})
    assert (after_resume.is_active, after_resume.delete_pending) == (was_active, True)
    # The next event is not delivered to it: no key read, no POST, no ledger row.
    assert posts == []
    assert secrets_calls_for_the_event == []
    assert await _rows(session_factory, sub.id) == []
    # Deleting it again finishes the delete, whether or not the key survived.
    assert finished.status_code == 204
    assert await _subscriptions(session_factory) == []
    assert fake_secrets.data == {}
    assert again.status_code == 404
    formatter = JSONFormatter("integration")
    assert not [r.name for r in caplog.records if KEY in formatter.format(r)]
    assert not [r.name for r in caplog.records if "upstream text" in formatter.format(r)]


@WAS_ACTIVE
async def test_a_refusal_after_an_unconfirmed_removal_never_makes_the_row_live_again(
    session_factory, fake_secrets, monkeypatch, was_active
):
    """The mark is forward-only. A first delete removes the key but its answer is
    lost; a second is refused before the secrets service acts (here a 403). Were a
    refusal to clear the mark, the row would receive events with its key gone, or,
    when paused, could be resumed without its key."""
    posts = _install_fake_post(monkeypatch)
    target = await _keyed_target(session_factory, fake_secrets, KEY, is_active=was_active)
    monkeypatch.setattr(
        signing_keys,
        "call_service",
        _after_the_secrets_service_acts(fake_secrets, httpx.ReadTimeout),
    )
    async with session_factory() as db:
        with pytest.raises(HTTPException):
            await webhooks_mod.delete_webhook(target.id, {"role": "admin"}, db)
    [first] = await _subscriptions(session_factory)
    assert fake_secrets.data == {}

    _heal(fake_secrets, monkeypatch)
    fake_secrets.answer["DELETE"] = (403, None)
    async with session_factory() as db:
        with pytest.raises(HTTPException) as caught:
            await webhooks_mod.delete_webhook(target.id, {"role": "admin"}, db)
    assert caught.value.status_code == 503

    [second] = await _subscriptions(session_factory)
    assert second.delete_started_at == first.delete_started_at is not None
    await _resume_is_refused_and_changes_nothing(session_factory, target.id, was_active)
    await _event(session_factory, "evt-after-two-attempts")
    assert posts == []
    assert await _rows(session_factory, target.id) == []


class _CommitFailsAt:
    """Wraps a real session's commit: the `n`th commit (1-based) raises without
    reaching the database, as a database lost at that moment would."""

    def __init__(self, db, n: int):
        self.real = db.commit
        self.n = n
        self.count = 0
        db.commit = self

    async def __call__(self):
        self.count += 1
        if self.count == self.n:
            raise ConnectionResetError("database went away")
        await self.real()


@WAS_ACTIVE
async def test_a_mark_that_cannot_be_committed_sends_nothing_and_leaves_the_row_live(
    session_factory, fake_secrets, monkeypatch, was_active
):
    """The first write fails: the key is not touched, so the row stays as it was,
    live with its key (a paused one can still be resumed), and delivering to it
    still works."""
    posts = _install_fake_post(monkeypatch)
    target = await _keyed_target(session_factory, fake_secrets, KEY, is_active=was_active)
    async with session_factory() as db:
        _CommitFailsAt(db, 1)
        with pytest.raises(ConnectionResetError):
            await webhooks_mod.delete_webhook(target.id, {"role": "admin"}, db)

    assert fake_secrets.calls == []
    assert list(fake_secrets.data) == [target.signing_key_id]
    [sub] = await _subscriptions(session_factory)
    assert (sub.is_active, sub.delete_pending) == (was_active, False)
    if not was_active:
        async with session_factory() as db:
            resumed = await webhooks_mod.update_webhook(
                target.id, WebhookUpdate(is_active=True), {"role": "admin"}, db
            )
        assert resumed.is_active is True
    msg = await _event(session_factory, "evt-after-the-failed-mark")
    assert [p["headers"][WEBHOOK_SIGNATURE_HEADER] for p in posts] == [sign_body(msg.data, KEY)]


@WAS_ACTIVE
async def test_a_row_that_cannot_be_deleted_after_its_key_went_stays_marked_until_deleted_again(
    session_factory, fake_secrets, monkeypatch, was_active
):
    """The third write fails after the key was removed: the row is kept, marked,
    not resumable, and receives nothing; the next delete reads the secrets
    service's not-found as removed and deletes the row."""
    posts = _install_fake_post(monkeypatch)
    target = await _keyed_target(session_factory, fake_secrets, KEY, is_active=was_active)
    async with session_factory() as db:
        _CommitFailsAt(db, 2)
        with pytest.raises(ConnectionResetError):
            await webhooks_mod.delete_webhook(target.id, {"role": "admin"}, db)

    assert fake_secrets.data == {}
    [sub] = await _subscriptions(session_factory)
    assert sub.delete_pending is True
    await _resume_is_refused_and_changes_nothing(session_factory, target.id, was_active)
    await _event(session_factory, "evt-after-the-failed-row-delete")
    assert posts == []

    async with session_factory() as db:
        resp = await webhooks_mod.delete_webhook(target.id, {"role": "admin"}, db)
    assert resp.status_code == 204
    assert await _subscriptions(session_factory) == []


@WAS_ACTIVE
async def test_a_delete_cancelled_after_the_key_went_stays_marked_until_deleted_again(
    session_factory, fake_secrets, monkeypatch, was_active
):
    """The request stops between the key's removal and the row's (a cancellation
    stands in for the process stopping): the row is kept, marked, not resumable,
    and receives nothing, and the next delete finishes it."""
    posts = _install_fake_post(monkeypatch)
    target = await _keyed_target(session_factory, fake_secrets, KEY, is_active=was_active)
    removed = asyncio.Event()

    async def _remove_then_hang(*args, **kwargs):
        resp = await fake_secrets(*args, **kwargs)
        removed.set()
        await asyncio.Event().wait()
        return resp

    monkeypatch.setattr(signing_keys, "call_service", _remove_then_hang)
    async with session_factory() as db:
        task = asyncio.create_task(webhooks_mod.delete_webhook(target.id, {"role": "admin"}, db))
        await asyncio.wait_for(removed.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert fake_secrets.data == {}
    [sub] = await _subscriptions(session_factory)
    assert sub.delete_pending is True
    await _resume_is_refused_and_changes_nothing(session_factory, target.id, was_active)
    await _event(session_factory, "evt-after-the-cancelled-delete")
    assert posts == []

    _heal(fake_secrets, monkeypatch)
    async with session_factory() as db:
        resp = await webhooks_mod.delete_webhook(target.id, {"role": "admin"}, db)
    assert resp.status_code == 204
    assert await _subscriptions(session_factory) == []


IN_FLIGHT_BODY = b'{"event":"reservation.created"}'


@pytest.mark.parametrize(
    ("arrange", "key_kept", "outcome", "ledger", "posts_sent"),
    [
        (
            lambda f, m: m.setattr(
                signing_keys, "call_service", _after_the_secrets_service_acts(f, httpx.ReadTimeout)
            ),
            False,
            "failed",
            [("failed", "signing key not found")],
            0,
        ),
        (
            lambda f, m: f.answer.__setitem__("DELETE", (403, None)),
            True,
            "delivered",
            [("delivered", None)],
            1,
        ),
    ],
    ids=["key-removed-answer-lost", "key-kept-delete-refused"],
)
async def test_a_fan_out_loaded_before_the_mark_finishes_its_delivery_to_the_marked_row(
    session_factory,
    fake_secrets,
    monkeypatch,
    caplog,
    arrange,
    key_kept,
    outcome,
    ledger,
    posts_sent,
):
    """INTEG-HOOK-11 and INTEG-HOOK-25: the mark binds when a fan-out loads its
    targets, as a pause does. A fan-out that loaded the subscription before the
    delete committed its mark is not interrupted: its delivery finishes without an
    error, and records `signing key not found` when the delete removed the key
    first (its answer lost here), or signs and POSTs when the key is still there.
    A fan-out loaded after the mark leaves the row out. No record holds the key."""
    posts = _install_fake_post(monkeypatch)
    caplog.set_level(logging.DEBUG)
    target = await _keyed_target(session_factory, fake_secrets, KEY)
    [loaded] = await delivery_mod.load_matching_targets(session_factory, "reservation.created")
    assert loaded.id == target.id

    arrange(fake_secrets, monkeypatch)
    async with session_factory() as db:
        with pytest.raises(HTTPException) as caught:
            await webhooks_mod.delete_webhook(target.id, {"role": "admin"}, db)
    assert caught.value.status_code == 503
    [sub] = await _subscriptions(session_factory)
    assert sub.delete_pending is True
    assert (target.signing_key_id in fake_secrets.data) is key_kept
    assert await delivery_mod.load_matching_targets(session_factory, "reservation.created") == []

    result = await _deliver(session_factory, loaded, event_id="evt-loaded-before-the-mark")

    assert result == outcome
    assert [(r.status, r.last_error) for r in await _rows(session_factory, target.id)] == ledger
    assert [p["headers"][WEBHOOK_SIGNATURE_HEADER] for p in posts] == [
        sign_body(IN_FLIGHT_BODY, KEY)
    ] * posts_sent
    formatter = JSONFormatter("integration")
    assert not [r.name for r in caplog.records if KEY in formatter.format(r)]


async def test_a_marked_row_can_be_paused_and_its_resume_is_refused_and_logged(
    session_factory, fake_secrets, monkeypatch, caplog
):
    """INTEG-HOOK-6 and INTEG-HOOK-9: pausing a subscription whose delete did not
    finish is allowed, and its answer, like the single read, carries
    `delete_pending`; a resume of it is refused with 409, logged with action
    `webhook_resume_refused`, and leaves it paused."""
    token = _admin_token()
    headers = {"Authorization": f"Bearer {token}"}
    async with _client(session_factory) as c:
        created = (await _register(c, token, secret=KEY)).json()
        monkeypatch.setattr(
            signing_keys,
            "call_service",
            _after_the_secrets_service_acts(fake_secrets, httpx.ReadTimeout),
        )
        refused = await c.delete(f"/webhooks/{created['id']}", headers=headers)
        caplog.set_level(logging.DEBUG)
        caplog.clear()
        paused = await c.patch(
            f"/webhooks/{created['id']}", json={"is_active": False}, headers=headers
        )
        single = await c.get(f"/webhooks/{created['id']}", headers=headers)
        resumed = await c.patch(
            f"/webhooks/{created['id']}", json={"is_active": True}, headers=headers
        )

    assert refused.status_code == 503
    assert paused.status_code == 200
    assert (paused.json()["id"], paused.json()["is_active"], paused.json()["delete_pending"]) == (
        created["id"],
        False,
        True,
    )
    assert single.status_code == 200
    assert (single.json()["is_active"], single.json()["delete_pending"]) == (False, True)
    assert (resumed.status_code, resumed.json()) == (409, {"detail": DELETE_PENDING})
    actions = [
        getattr(r, "action", None) for r in caplog.records if r.name == "app.routers.webhooks"
    ]
    assert actions == ["webhook_active_changed", "webhook_resume_refused"]
    [refusal] = [
        r for r in caplog.records if getattr(r, "action", None) == "webhook_resume_refused"
    ]
    assert (refusal.levelname, refusal.webhook_id) == ("WARNING", created["id"])
    [row] = await _subscriptions(session_factory)
    assert (row.is_active, row.delete_pending) == (False, True)


async def test_a_live_row_whose_key_is_already_gone_is_recorded_failed_and_deleted_on_request(
    session_factory, fake_secrets, monkeypatch, caplog
):
    """A row a lost delete answer left behind before issue #1771: active, not
    marked, its key removed from the secrets service. Its deliveries do not crash
    the handler, send nothing, and do not retry: each is a `failed` row with
    `signing key not found`, which the deliveries route shows, while the other
    subscriptions are delivered and the event is acked. No record holds either
    key. A delete of it finishes in one request."""
    posts = _install_fake_post(monkeypatch)
    healthy = await _keyed_target(session_factory, fake_secrets, "key-of-the-healthy-one")
    orphan = await _keyed_target(session_factory, fake_secrets, KEY)
    fake_secrets.data.pop(orphan.signing_key_id)
    caplog.set_level(logging.DEBUG)

    msg = await _event(session_factory, "evt-orphan")

    assert msg.acked and msg.nak_delay is None
    assert [p["url"] for p in posts] == [healthy.target_url]
    [row] = await _rows(session_factory, orphan.id)
    assert (row.status, row.attempts, row.response_status, row.last_error) == (
        "failed",
        0,
        None,
        "signing key not found",
    )
    formatter = JSONFormatter("integration")
    logged = [formatter.format(r) for r in caplog.records]
    assert not [line for line in logged if KEY in line or "key-of-the-healthy-one" in line]
    assert any(getattr(r, "action", None) == "webhook_signing_key_missing" for r in caplog.records)

    token = _admin_token()
    async with _client(session_factory) as c:
        ledger = await c.get(
            f"/webhooks/{orphan.id}/deliveries", headers={"Authorization": f"Bearer {token}"}
        )
        deleted = await c.delete(
            f"/webhooks/{orphan.id}", headers={"Authorization": f"Bearer {token}"}
        )
    assert [d["last_error"] for d in ledger.json()] == ["signing key not found"]
    assert deleted.status_code == 204
    assert [s.id for s in await _subscriptions(session_factory)] == [healthy.id]


# --- resuming a subscription ------------------------------------------------------


async def _keyless_subscription(session_factory) -> WebhookSubscription:
    """A row as migration 0003 leaves it: paused, with no signing key."""
    async with session_factory() as s:
        sub = WebhookSubscription(
            target_url="https://recv.example/hook",
            event_types=["reservation.created"],
            is_active=False,
        )
        s.add(sub)
        await s.commit()
        return sub


async def test_resuming_a_subscription_without_a_key_is_409_and_changes_nothing(
    session_factory, fake_secrets, caplog
):
    sub = await _keyless_subscription(session_factory)
    caplog.set_level(logging.WARNING, logger="app.routers.webhooks")
    token = _admin_token()
    async with _client(session_factory) as c:
        resp = await c.patch(
            f"/webhooks/{sub.id}",
            json={"is_active": True},
            headers={"Authorization": f"Bearer {token}"},
        )
        paused_again = await c.patch(
            f"/webhooks/{sub.id}",
            json={"is_active": False},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert resp.status_code == 409
    assert resp.json() == {"detail": NO_KEY}
    [record] = [r for r in caplog.records if r.name == "app.routers.webhooks"]
    assert record.action == "webhook_resume_refused"
    assert record.webhook_id == str(sub.id)
    [row] = await _subscriptions(session_factory)
    assert row.is_active is False
    # Pausing it again is allowed: only a resume is refused.
    assert paused_again.status_code == 200
    assert fake_secrets.calls == []


async def test_resuming_a_subscription_with_a_key_is_allowed(session_factory, fake_secrets):
    token = _admin_token()
    async with _client(session_factory) as c:
        created = (await _register(c, token)).json()
        headers = {"Authorization": f"Bearer {token}"}
        paused = await c.patch(
            f"/webhooks/{created['id']}", json={"is_active": False}, headers=headers
        )
        resumed = await c.patch(
            f"/webhooks/{created['id']}", json={"is_active": True}, headers=headers
        )
    assert (paused.status_code, resumed.status_code) == (200, 200)
    assert resumed.json()["is_active"] is True


async def test_resume_direct_without_a_key_raises_before_any_change(session_factory):
    from app.schemas.webhook import WebhookUpdate

    sub = await _keyless_subscription(session_factory)
    async with session_factory() as db:
        with pytest.raises(HTTPException) as caught:
            await webhooks_mod.update_webhook(
                sub.id, WebhookUpdate(is_active=True), {"role": "admin"}, db
            )
        assert caught.value.status_code == 409
        assert caught.value.detail == NO_KEY
        assert not db.dirty
    [row] = await _subscriptions(session_factory)
    assert row.is_active is False


# --- delivery ------------------------------------------------------------------


async def test_delivery_reads_the_key_over_the_internal_route_and_signs_with_it(
    session_factory, fake_secrets, monkeypatch
):
    calls = _install_fake_post(monkeypatch)
    target = await _keyed_target(session_factory, fake_secrets, KEY)
    key_id = target.signing_key_id

    assert await _deliver(session_factory, target) == "delivered"

    [post] = calls
    body = b'{"event":"reservation.created"}'
    assert post["headers"][WEBHOOK_SIGNATURE_HEADER] == sign_body(body, KEY)
    [(method, path, auth)] = fake_secrets.calls
    assert (method, path) == ("GET", f"/internal/secrets/{key_id}/value")
    assert auth.token == settings.internal_api_token


@pytest.mark.parametrize(
    "case",
    [
        "deleted-in-secrets",
        "no-key-id",
        "empty-value",
        "value-replaced-without-field",
        "another-subscriptions-key",
        "an-unrelated-secret",
    ],
)
async def test_a_key_that_is_gone_fails_the_delivery_without_sending(
    session_factory, fake_secrets, monkeypatch, caplog, case
):
    calls = _install_fake_post(monkeypatch)
    subscription_id = uuid.uuid4()
    key_id = None if case == "no-key-id" else fake_secrets.put(KEY, subscription_id)
    if case == "deleted-in-secrets":
        fake_secrets.data.clear()
    elif case == "empty-value":
        fake_secrets.data[key_id] = {"hmac_key": ""}
    elif case == "value-replaced-without-field":
        fake_secrets.data[key_id] = {"other": KEY}
    elif case == "another-subscriptions-key":
        fake_secrets.names[key_id] = signing_keys.signing_key_name(uuid.uuid4())
    elif case == "an-unrelated-secret":
        fake_secrets.names[key_id] = "hypervisor-credential"
    target = await _target_with_key(session_factory, key_id, subscription_id)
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
    target = await _keyed_target(session_factory, fake_secrets, KEY)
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


async def test_an_unavailable_key_naks_the_event_and_the_redelivery_sends_only_what_is_owed(
    session_factory, fake_secrets, monkeypatch
):
    """Two subscriptions; the secrets service cannot read the second one's key. The
    first is delivered, the message is NAK'd, and the redelivery (key readable again)
    sends the second without sending the first twice."""
    calls = _install_fake_post(monkeypatch)
    first = await _keyed_target(session_factory, fake_secrets, "key-one")
    second = await _keyed_target(session_factory, fake_secrets, "key-two")
    second_key = second.signing_key_id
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
    await _keyed_target(session_factory, fake_secrets, KEY)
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


async def test_each_signing_key_failure_reads_as_its_summary_and_fixed_reason(fake_secrets):
    """INTEG-HOOK-28: every failure of the module is raised as `<summary> (<reason>)`,
    the reason being a status, a transport class name, or a fixed code, so whatever
    prints the exception prints only that."""
    raised = []
    fake_secrets.down.add("GET")
    with pytest.raises(SigningKeyUnavailable) as unavailable:
        await fetch_signing_key(uuid.uuid4(), SUBSCRIPTION_ID)
    raised.append(unavailable.value)
    fake_secrets.down.clear()
    with pytest.raises(SigningKeyMissing) as missing:
        await fetch_signing_key(uuid.uuid4(), SUBSCRIPTION_ID)
    raised.append(missing.value)
    fake_secrets.answer["POST"] = (500, None)
    with pytest.raises(SigningKeyStoreError) as store_failed:
        await store_signing_key(SUBSCRIPTION_ID, KEY)
    raised.append(store_failed.value)
    key_id = fake_secrets.put(KEY, SUBSCRIPTION_ID)
    fake_secrets.in_use.add(key_id)
    with pytest.raises(SigningKeyInUse) as in_use:
        await delete_signing_key(key_id)
    raised.append(in_use.value)

    assert [(type(e).__name__, str(e), e.args) for e in raised] == [
        (
            "SigningKeyUnavailable",
            "signing key unavailable (unreachable, ConnectError)",
            ("signing key unavailable (unreachable, ConnectError)",),
        ),
        (
            "SigningKeyMissing",
            "signing key missing (HTTP 404)",
            ("signing key missing (HTTP 404)",),
        ),
        (
            "SigningKeyStoreError",
            "signing key store failed (HTTP 500)",
            ("signing key store failed (HTTP 500)",),
        ),
        (
            "SigningKeyInUse",
            "signing key store failed (HTTP 409)",
            ("signing key store failed (HTTP 409)",),
        ),
    ]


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
    target = await _keyed_target(session_factory, fake_secrets, KEY)

    assert await _deliver(session_factory, target) == "failed"

    assert calls == []
    assert fake_secrets.calls == []
    [row] = await _rows(session_factory, target.id)
    assert row.last_error == "destination not allowed"
