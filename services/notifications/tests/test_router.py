import base64
import contextlib
import json
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone

import httpx
import jwt
import pytest
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.notification import Notification
from app.routers.notifications import (
    _caller_id,
    delete_notification,
    get_bearer_credentials,
    get_current_user_payload,
    get_unread_count,
    list_notifications,
    mark_all_read,
    mark_read,
)
from app.schemas.preferences import DEFAULT_EVENT_TYPES
from app.services import notification_service
from app.services.preferences_client import PreferencesClient, set_preferences_client
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from herd_common.internal_client import internal_client_lifespan
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

TEST_DATABASE_URL = "sqlite+aiosqlite:///:memory:"

engine = create_async_engine(TEST_DATABASE_URL, echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)


async def override_get_db():
    async with TestSessionLocal() as session:
        yield session


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


_user_id = uuid.uuid4()
_other_user_id = uuid.uuid4()


@pytest.fixture(autouse=True)
def _user_profile_url(monkeypatch):
    monkeypatch.setattr(settings, "user_profile_service_url", "http://user-profile:8000/")


@contextlib.asynccontextmanager
async def _user_profile(get=None, patch=None) -> AsyncIterator[list[httpx.Request]]:
    """user-profile answering through the service's pooled client (issue #1346) on
    an httpx.MockTransport, so the real call_service builds each request; yields
    every request in order."""
    seen: list[httpx.Request] = []
    handlers = {"GET": get, "PATCH": patch}

    def _handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        handler = handlers.get(request.method)
        assert handler is not None, f"unexpected {request.method} to user-profile"
        return handler(request)

    async with internal_client_lifespan(transport=httpx.MockTransport(_handle)):
        yield seen


def _answer(status: int, body: object):
    return lambda _request: httpx.Response(status, json=body)


def _raise(exc: Exception):
    def _handler(_request: httpx.Request) -> httpx.Response:
        raise exc

    return _handler


def _phases(seconds: float) -> dict[str, float]:
    return {"connect": seconds, "read": seconds, "write": seconds, "pool": seconds}


def _payload_for(user_id: uuid.UUID):
    def _payload():
        return {"sub": str(user_id), "role": "user"}

    return _payload


def _credentials_for(user_id: uuid.UUID):
    def _creds():
        return HTTPAuthorizationCredentials(scheme="Bearer", credentials=f"token-{user_id}")

    return _creds


@pytest.fixture
async def user_client():
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user_payload] = _payload_for(_user_id)
    app.dependency_overrides[get_bearer_credentials] = _credentials_for(_user_id)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest.fixture
async def other_user_client():
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user_payload] = _payload_for(_other_user_id)
    app.dependency_overrides[get_bearer_credentials] = _credentials_for(_other_user_id)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest.fixture
async def no_auth_client():
    app.dependency_overrides[get_db] = override_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


async def _seed_notification(
    user_id: uuid.UUID,
    *,
    event_type: str = "reservation.created",
    title: str = "Test",
    body: str = "body",
) -> uuid.UUID:
    async with TestSessionLocal() as session:
        n = await notification_service.create(
            session,
            user_id=user_id,
            event_type=event_type,
            title=title,
            body=body,
            data={"reservation_id": str(uuid.uuid4())},
        )
        return n.id


# --- List / count ---


@pytest.mark.asyncio
async def test_list_empty(user_client):
    resp = await user_client.get("/notifications")
    assert resp.status_code == 200
    data = resp.json()
    assert data == {"items": [], "total": 0, "unread": 0}


@pytest.mark.asyncio
async def test_list_returns_only_caller_notifications(user_client):
    mine = await _seed_notification(_user_id, title="mine")
    await _seed_notification(_other_user_id, title="theirs")
    resp = await user_client.get("/notifications")
    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] == 1
    assert data["unread"] == 1
    assert data["items"][0]["id"] == str(mine)
    assert data["items"][0]["title"] == "mine"


@pytest.mark.asyncio
async def test_unread_count(user_client):
    await _seed_notification(_user_id)
    await _seed_notification(_user_id)
    resp = await user_client.get("/notifications/unread-count")
    assert resp.status_code == 200
    assert resp.json() == {"count": 2}


@pytest.mark.asyncio
async def test_unread_only_filter(user_client):
    n1 = await _seed_notification(_user_id, title="read")
    async with TestSessionLocal() as session:
        await notification_service.mark_read(session, _user_id, n1)
    await _seed_notification(_user_id, title="unread")

    resp = await user_client.get("/notifications?unread_only=true")
    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] == 2
    assert data["unread"] == 1
    assert len(data["items"]) == 1
    assert data["items"][0]["title"] == "unread"


@pytest.mark.asyncio
async def test_list_unauthenticated(no_auth_client):
    resp = await no_auth_client.get("/notifications")
    assert resp.status_code == 401


# --- Mark read ---


@pytest.mark.asyncio
async def test_mark_read(user_client):
    nid = await _seed_notification(_user_id)
    resp = await user_client.patch(f"/notifications/{nid}/read")
    assert resp.status_code == 200
    assert resp.json()["read_at"] is not None


@pytest.mark.asyncio
async def test_mark_read_foreign_notification_returns_404(user_client):
    nid = await _seed_notification(_other_user_id)
    resp = await user_client.patch(f"/notifications/{nid}/read")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_mark_all_read(user_client):
    await _seed_notification(_user_id)
    await _seed_notification(_user_id)
    resp = await user_client.post("/notifications/read-all")
    assert resp.status_code == 200
    assert resp.json() == {"updated": 2}
    resp = await user_client.get("/notifications/unread-count")
    assert resp.json() == {"count": 0}


# --- Delete ---


@pytest.mark.asyncio
async def test_delete_own(user_client):
    nid = await _seed_notification(_user_id)
    resp = await user_client.delete(f"/notifications/{nid}")
    assert resp.status_code == 204


@pytest.mark.asyncio
async def test_delete_foreign_returns_404(user_client):
    nid = await _seed_notification(_other_user_id)
    resp = await user_client.delete(f"/notifications/{nid}")
    assert resp.status_code == 404


# --- Preferences proxy ---


async def test_get_preferences_proxies_user_profile(user_client):
    upstream = {
        "user_id": str(_user_id),
        "saved_filters": {},
        "page_sizes": {},
        "extras": {"notifications": {"channels": {"in_app": False}, "events": {}}},
        "updated_at": "2026-04-20T00:00:00+00:00",
    }
    async with _user_profile(get=_answer(200, upstream)) as seen:
        resp = await user_client.get("/notifications/preferences")

    assert resp.status_code == 200
    data = resp.json()
    assert data["channels"]["in_app"] is False
    assert data["events"]["reservation.created"] is True
    # One GET to user-profile's /preferences as the caller, within
    # USER_PROFILE_TIMEOUT_SECONDS (10 by default) a phase.
    [request] = seen
    assert request.method == "GET"
    assert str(request.url) == "http://user-profile:8000/preferences"
    assert request.headers["authorization"] == f"Bearer token-{_user_id}"
    assert "x-internal-token" not in request.headers
    assert request.extensions["timeout"] == _phases(10.0)


def _prefs_upstream(stored: dict) -> dict:
    return {
        "user_id": str(_user_id),
        "saved_filters": {},
        "page_sizes": {},
        "extras": {"notifications": stored},
        "updated_at": "2026-04-20T00:00:00+00:00",
    }


_CHANNEL_DEFAULTS = {"in_app": True, "email": False, "chat": False, "webhook": False}
_ALL_OFF = {"channels": dict.fromkeys(_CHANNEL_DEFAULTS, False), "events": {}}


# What a body names is what is sent as changed (INTEG-PREFS-5): never a channel it leaves
# out, whose default would then be stored over the user's own choice.
@pytest.mark.parametrize(
    ("body", "channels", "events"),
    [
        ({}, {}, {}),
        ({"channels": None, "events": None}, {}, {}),
        ({"channels": {}, "events": {}}, {}, {}),
        *(({"channels": {n: v}}, {n: v}, {}) for n in _CHANNEL_DEFAULTS for v in (True, False)),
        ({"channels": _CHANNEL_DEFAULTS}, _CHANNEL_DEFAULTS, {}),
        ({"channels": {"pager": True}}, {}, {}),
        ({"events": {"reservation.failed": False}}, {}, {"reservation.failed": False}),
        ({"events": {"no.such_event": True}}, {}, {"no.such_event": True}),
        ({"channels": {"chat": True}, "events": {"a": False}}, {"chat": True}, {"a": False}),
    ],
)
async def test_put_preferences_sends_the_switches_the_body_names(
    user_client, body, channels, events
):
    async with _user_profile(patch=_answer(200, _prefs_upstream(_ALL_OFF))) as seen:
        resp = await user_client.put("/notifications/preferences", json=body)

    assert resp.status_code == 200
    # One PATCH to user-profile as the caller, and no read before it, within
    # USER_PROFILE_TIMEOUT_SECONDS (10 by default) a phase.
    [request] = seen
    assert request.method == "PATCH"
    assert str(request.url) == "http://user-profile:8000/preferences"
    assert request.headers["authorization"] == f"Bearer token-{_user_id}"
    assert "x-internal-token" not in request.headers
    assert request.extensions["timeout"] == _phases(10.0)
    assert json.loads(request.content) == {
        "notification_switches": {
            "changed": {"channels": channels, "events": events},
            "defaults": {
                "channels": _CHANNEL_DEFAULTS,
                "events": dict.fromkeys(DEFAULT_EVENT_TYPES, True),
            },
        }
    }


async def test_put_preferences_answers_what_user_profile_stored(user_client):
    """Another save's choices included, and never the body put over an older copy."""
    stored = {"channels": {"email": True}, "events": {"reservation.created": False}}
    async with _user_profile(patch=_answer(200, _prefs_upstream(stored))):
        resp = await user_client.put(
            "/notifications/preferences", json={"events": {"reservation.failed": False}}
        )
    assert resp.status_code == 200
    assert resp.json() == {
        "channels": {**_CHANNEL_DEFAULTS, "email": True},
        "events": {**dict.fromkeys(DEFAULT_EVENT_TYPES, True), "reservation.created": False},
    }


@pytest.mark.parametrize("value", [None, "text", 5, []])
async def test_a_channel_that_is_no_boolean_is_a_422_before_any_call(user_client, value):
    async with _user_profile() as seen:
        resp = await user_client.put(
            "/notifications/preferences", json={"channels": {"email": value}}
        )
    assert resp.status_code == 422
    assert [item["loc"] for item in resp.json()["detail"]] == [["body", "channels", "email"]]
    assert seen == []


# A save that got no usable answer may have been stored, so it drops the entry too.
@pytest.mark.parametrize(
    ("patch", "status"),
    [
        (_answer(200, _prefs_upstream(_ALL_OFF)), 200),
        (_answer(200, []), 503),
        (_answer(500, {}), 503),
        (_raise(httpx.ReadTimeout("user-profile slow")), 503),
    ],
    ids=["stored", "unusable-answer", "error", "timeout"],
)
async def test_put_preferences_drops_the_callers_cached_entry(user_client, patch, status):
    client = PreferencesClient(base_url="http://user-profile:8000", internal_token="t")
    set_preferences_client(client)
    try:
        async with _user_profile(get=_answer(200, _prefs_upstream({}))) as seen:
            for user_id in (_user_id, _other_user_id):
                assert (await client.get(user_id)).channel_enabled("in_app") is True
            assert len(seen) == 2
        async with _user_profile(patch=patch, get=_answer(200, _prefs_upstream(_ALL_OFF))):
            resp = await user_client.put("/notifications/preferences", json={})
            assert resp.status_code == status
            assert (await client.get(_user_id)).channel_enabled("in_app") is False
            assert (await client.get(_other_user_id)).channel_enabled("in_app") is True
    finally:
        set_preferences_client(None)


async def test_get_preferences_predating_failed_reads_it_on(user_client):
    stored = {"channels": {"in_app": True}, "events": {"reservation.created": False}}
    async with _user_profile(get=_answer(200, _prefs_upstream(stored))):
        resp = await user_client.get("/notifications/preferences")
    assert resp.status_code == 200
    assert resp.json()["events"]["reservation.failed"] is True
    assert resp.json()["events"]["reservation.created"] is False


# --- Health ---


@pytest.mark.asyncio
async def test_health(user_client):
    resp = await user_client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["service"] == "notifications"


# --- Direct handler calls ---
#
# The ASGI-transport tests above exercise the routes end-to-end, but coverage's
# trace function does not always attribute lines run inside the AnyIO worker that
# Starlette dispatches the handler on. Calling the handler coroutines directly
# (with a real SQLite session) pins the branch coverage for the 404/return arms
# deterministically.


def _payload(user_id: uuid.UUID) -> dict:
    return {"sub": str(user_id), "role": "user"}


@pytest.mark.asyncio
async def test_mark_read_handler_returns_notification_and_404():
    nid = await _seed_notification(_user_id)
    async with TestSessionLocal() as session:
        result = await mark_read(nid, db=session, payload=_payload(_user_id))
    assert result.id == nid

    foreign = await _seed_notification(_other_user_id)
    async with TestSessionLocal() as session:
        with pytest.raises(HTTPException) as exc:
            await mark_read(foreign, db=session, payload=_payload(_user_id))
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_mark_all_read_handler_returns_count():
    await _seed_notification(_user_id)
    await _seed_notification(_user_id)
    async with TestSessionLocal() as session:
        result = await mark_all_read(db=session, payload=_payload(_user_id))
    assert result.updated == 2


@pytest.mark.asyncio
async def test_delete_handler_404_on_foreign():
    foreign = await _seed_notification(_other_user_id)
    async with TestSessionLocal() as session:
        with pytest.raises(HTTPException) as exc:
            await delete_notification(foreign, db=session, payload=_payload(_user_id))
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_unread_count_handler_returns_count():
    await _seed_notification(_user_id)
    await _seed_notification(_user_id)
    async with TestSessionLocal() as session:
        result = await get_unread_count(db=session, payload=_payload(_user_id))
    assert result.count == 2


@pytest.mark.asyncio
async def test_list_handler_returns_items():
    await _seed_notification(_user_id, title="hello")
    async with TestSessionLocal() as session:
        result = await list_notifications(
            limit=50, offset=0, unread_only=False, db=session, payload=_payload(_user_id)
        )
    assert result.total == 1
    assert result.items[0].title == "hello"


# --- get_bearer_credentials: real JWT validation ---


def _make_creds(token: str) -> HTTPAuthorizationCredentials:
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


def test_get_bearer_credentials_accepts_valid_token():
    token = jwt.encode(
        {"sub": str(uuid.uuid4())}, settings.secret_key, algorithm=settings.algorithm
    )
    creds = _make_creds(token)
    out = get_bearer_credentials(credentials=creds)
    assert out.credentials == token


def test_get_bearer_credentials_rejects_garbage_token():
    with pytest.raises(HTTPException) as exc:
        get_bearer_credentials(credentials=_make_creds("not-a-jwt"))
    assert exc.value.status_code == 401


def test_get_bearer_credentials_rejects_token_without_sub():
    token = jwt.encode({"role": "user"}, settings.secret_key, algorithm=settings.algorithm)
    with pytest.raises(HTTPException) as exc:
        get_bearer_credentials(credentials=_make_creds(token))
    assert exc.value.status_code == 401
    assert exc.value.detail == "Could not validate credentials"
    assert exc.value.headers == {"WWW-Authenticate": "Bearer"}
    assert type(exc.value.__cause__) is jwt.InvalidTokenError
    assert str(exc.value.__cause__) == "missing sub"


# PyJWT cannot prepare an HMAC key from this (it is a PEM public key block) and
# raises InvalidKeyError, a PyJWTError that is not an InvalidTokenError.
_ASYMMETRIC_SHAPED_KEY = (
    "-----BEGIN PUBLIC KEY-----\nMFkwEwYHKoZIzj0CAQYIKoZIzj0DAQc=\n-----END PUBLIC KEY-----\n"
)


def _unsigned_token(payload: dict) -> str:
    def _segment(obj: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    return f"{_segment({'alg': 'none', 'typ': 'JWT'})}.{_segment(payload)}."


def test_get_bearer_credentials_service_algorithm_is_hs256_in_this_suite():
    assert settings.algorithm == "HS256"


def test_get_bearer_credentials_rejects_alg_none():
    token = _unsigned_token({"sub": str(uuid.uuid4())})
    with pytest.raises(HTTPException) as exc:
        get_bearer_credentials(credentials=_make_creds(token))
    assert exc.value.status_code == 401
    assert exc.value.detail == "Could not validate credentials"


def test_get_bearer_credentials_rejects_another_hmac_algorithm():
    token = jwt.encode({"sub": str(uuid.uuid4())}, settings.secret_key, algorithm="HS512")
    with pytest.raises(HTTPException) as exc:
        get_bearer_credentials(credentials=_make_creds(token))
    assert exc.value.status_code == 401
    assert exc.value.detail == "Could not validate credentials"


def test_get_bearer_credentials_gives_decode_exactly_the_configured_algorithm(monkeypatch):
    from herd_common import jwt_codec

    seen: list = []
    real_decode = jwt_codec.jwt.decode

    def recording_decode(*args, **kwargs):
        seen.append(kwargs.get("algorithms"))
        return real_decode(*args, **kwargs)

    monkeypatch.setattr(jwt_codec.jwt, "decode", recording_decode)
    good = jwt.encode({"sub": str(uuid.uuid4())}, settings.secret_key, algorithm=settings.algorithm)
    get_bearer_credentials(credentials=_make_creds(good))
    with pytest.raises(HTTPException):
        get_bearer_credentials(credentials=_make_creds(_unsigned_token({"sub": "x"})))
    assert seen == [[settings.algorithm], [settings.algorithm]]


def test_get_bearer_credentials_logs_a_key_error_once_by_class_name(monkeypatch, caplog):
    import json as _json
    import logging

    from herd_common.logging import JSONFormatter

    caplog.set_level(logging.DEBUG, logger="app.routers.notifications")
    token = jwt.encode(
        {"sub": str(uuid.uuid4())}, settings.secret_key, algorithm=settings.algorithm
    )
    monkeypatch.setattr(settings, "secret_key", _ASYMMETRIC_SHAPED_KEY)
    with pytest.raises(HTTPException):
        get_bearer_credentials(credentials=_make_creds(token))
    records = [r for r in caplog.records if r.name == "app.routers.notifications"]
    assert len(records) == 1
    formatted = JSONFormatter("notifications").format(records[0])
    logged = _json.loads(formatted)
    assert logged["level"] == "ERROR"
    assert logged["message"] == (
        "access token not checked: the configured key is unusable (InvalidKeyError)"
    )
    assert logged["action"] == "jwt_key_unusable"
    assert logged["error_class"] == "InvalidKeyError"
    assert "BEGIN PUBLIC KEY" not in formatted


def test_get_bearer_credentials_does_not_log_a_token_without_sub(caplog):
    import logging

    caplog.set_level(logging.DEBUG, logger="app.routers.notifications")
    token = jwt.encode({"role": "user"}, settings.secret_key, algorithm=settings.algorithm)
    with pytest.raises(HTTPException):
        get_bearer_credentials(credentials=_make_creds(token))
    assert [r for r in caplog.records if r.name == "app.routers.notifications"] == []


def test_get_bearer_credentials_answers_401_for_a_key_pyjwt_cannot_use(monkeypatch):
    token = jwt.encode(
        {"sub": str(uuid.uuid4())}, settings.secret_key, algorithm=settings.algorithm
    )
    monkeypatch.setattr(settings, "secret_key", _ASYMMETRIC_SHAPED_KEY)
    with pytest.raises(HTTPException) as exc:
        get_bearer_credentials(credentials=_make_creds(token))
    assert exc.value.status_code == 401
    assert exc.value.detail == "Could not validate credentials"


# --- _caller_id: invalid subject ---


def test_caller_id_rejects_non_uuid_subject():
    with pytest.raises(HTTPException) as exc:
        _caller_id({"sub": "not-a-uuid"})
    assert exc.value.status_code == 401


def test_caller_id_rejects_missing_subject():
    with pytest.raises(HTTPException) as exc:
        _caller_id({})
    assert exc.value.status_code == 401


# --- Preferences proxy: upstream error branches ---


@pytest.mark.parametrize(
    "exc",
    [
        httpx.ConnectError("user-profile down"),
        httpx.ReadTimeout("user-profile slow"),
        httpx.PoolTimeout("no pooled connection free"),
    ],
    ids=["connect-error", "read-timeout", "pool-timeout"],
)
async def test_get_preferences_returns_503_on_transport_error(user_client, exc):
    async with _user_profile(get=_raise(exc)):
        resp = await user_client.get("/notifications/preferences")
    assert resp.status_code == 503
    assert resp.json() == {"detail": "user-profile unreachable"}


async def test_get_preferences_returns_503_on_upstream_4xx(user_client):
    async with _user_profile(get=_answer(404, {})):
        resp = await user_client.get("/notifications/preferences")
    assert resp.status_code == 503
    assert resp.json() == {"detail": "user-profile error: 404"}


@pytest.mark.parametrize(
    "exc",
    [
        httpx.ConnectError("user-profile down"),
        httpx.ReadTimeout("user-profile slow"),
        httpx.PoolTimeout("no pooled connection free"),
    ],
    ids=["connect-error", "read-timeout", "pool-timeout"],
)
async def test_put_preferences_returns_503_on_transport_error(user_client, exc):
    async with _user_profile(patch=_raise(exc)):
        resp = await user_client.put(
            "/notifications/preferences", json={"events": {"reservation.completed": False}}
        )
    assert resp.status_code == 503
    assert resp.json() == {"detail": "user-profile unreachable"}


async def test_put_preferences_returns_503_on_upstream_4xx(user_client):
    async with _user_profile(patch=_answer(500, {})):
        resp = await user_client.put(
            "/notifications/preferences", json={"events": {"reservation.completed": False}}
        )
    assert resp.status_code == 503
    assert resp.json() == {"detail": "user-profile error: 500"}


async def test_put_preferences_relays_a_user_profile_413_as_413(user_client):
    """Issue #1466: user-profile refusing the update for its size is the
    client's error, not user-profile being down: the answer is 413, never 503."""
    from app.routers.notifications import PREFERENCES_TOO_LARGE_DETAIL

    async with _user_profile(patch=_answer(413, {"detail": "too large"})):
        resp = await user_client.put(
            "/notifications/preferences", json={"events": {"reservation.completed": False}}
        )
    assert resp.status_code == 413
    assert resp.json() == {"detail": PREFERENCES_TOO_LARGE_DETAIL}


# Issue #1589: the list is newest first, and notifications written in one
# transaction share created_at, so the id (ascending) is the last sort key. The
# tied block is inserted in an order that is neither ascending nor descending by
# id, so neither a forward nor a backward scan of SQLite's (user_id, created_at)
# index yields the order under test without the id key.
_TIE = datetime(2026, 3, 1, 12, 0, 0, tzinfo=timezone.utc)
_TIE_INSERT_ORDER = [4, 1, 7, 3, 6, 2, 5]


def _tie_id(n: int) -> uuid.UUID:
    return uuid.UUID(int=(0x1589 << 64) | n)


@pytest.mark.parametrize("limit", [1, 2, 3, 4, 200])
async def test_list_breaks_created_at_ties_by_id(user_client, limit):
    rows = [(100, _TIE + timedelta(hours=1))]
    rows += [(n, _TIE) for n in _TIE_INSERT_ORDER]
    rows += [(50, _TIE - timedelta(hours=1))]
    async with TestSessionLocal() as session:
        for n, created in rows:
            session.add(
                Notification(
                    id=_tie_id(n),
                    user_id=_user_id,
                    event_type="reservation.created",
                    title="t",
                    body="b",
                    data={},
                    created_at=created,
                )
            )
            await session.flush()
        # Another user's notifications on the same instant never reach the page.
        for n in _TIE_INSERT_ORDER:
            session.add(
                Notification(
                    id=_tie_id(1000 + n),
                    user_id=_other_user_id,
                    event_type="reservation.created",
                    title="t",
                    body="b",
                    data={},
                    created_at=_TIE,
                )
            )
        await session.commit()
    expected = [str(_tie_id(n)) for n in (100, 1, 2, 3, 4, 5, 6, 7, 50)]
    seen: list[str] = []
    for offset in range(0, len(expected), limit):
        resp = await user_client.get("/notifications", params={"offset": offset, "limit": limit})
        assert resp.status_code == 200
        assert resp.json()["total"] == len(expected)
        seen += [item["id"] for item in resp.json()["items"]]
    assert seen == expected
