"""What notifications does when another service's 200 cannot be used (issue #2256).

Five reads, each with the documented answer of its other failures:

- the preferences proxy: 503, and a write sends nothing to user-profile (INTEG-PREFS-3);
- the consumer's preferences read: the defaults for this event only (INTEG-PREFS-6,
  INTEG-PREFS-7);
- a user's contact: none, not cached (INTEG-OUT-5, INTEG-OUT-6);
- the admins and a device's holders: none, the admins not cached (INTEG-HEALTH-4 to
  INTEG-HEALTH-6).

None is an exception, which would answer 500 or retry the event, and nothing of the body
reaches an answer or a log line.
"""

import contextlib
import json
import logging
import uuid
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from app.config import settings
from app.database import Base
from app.main import app
from app.models.notification import Notification
from app.routers.notifications import get_bearer_credentials, get_current_user_payload
from app.schemas.preferences import NotificationPreferences
from app.services import health_recipients, nats_consumer
from app.services.contact_client import ContactClient
from app.services.health_recipients import AdminListClient, resolve_health_recipients
from app.services.preferences_client import PreferencesClient, set_preferences_client
from fastapi.security import HTTPAuthorizationCredentials
from herd_common.internal_client import internal_client_lifespan
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

MARKER = "peer-body-marker-c07b"
USER = uuid.uuid4()
ID = "abcdef01-2345-4678-9abc-def012345678"
NUMBER = int("1" * 32)  # a JSON integer whose text `uuid.UUID` reads


def _nested_past_the_parser() -> bytes:
    """An array nested at twice the first doubled depth `json.loads` refuses here, found
    in the thread the product parses in (docs/specs/TESTING.md, issue #1487)."""
    depth = 1_000
    while depth < 2_048_000:
        try:
            json.loads(b"[" * depth + b"]" * depth)
        except RecursionError:
            return b"[" * (2 * depth) + b"]" * (2 * depth)
        depth *= 2
    raise AssertionError("json.loads parsed every depth tried")


# Body, and the reader's fixed reason. None is the body nested past the parser.
UNREADABLE: dict[str, tuple[object, str]] = {
    "not_json": (f"<html>{MARKER}</html>".encode(), "not_json"),
    "empty": (b"", "not_json"),
    "too_deep": (None, "too_deep"),
    "null": (b"null", "wrong_type"),
    "text": (MARKER, "wrong_type"),
    "empty_text": ("", "wrong_type"),
    "number": (NUMBER, "wrong_type"),
    "true": (b"true", "wrong_type"),
    "false": (b"false", "wrong_type"),
}
_OPTED_OUT = {"channels": {"in_app": False}, "events": {"reservation.created": False}}
PREFERENCES = {
    **UNREADABLE,
    "list": ([{"extras": {"notifications": _OPTED_OUT}}], "wrong_type"),
    "empty_list": ([], "wrong_type"),
    "extras_missing": ({"note": MARKER}, "wrong_field"),
    "extras_null": ({"extras": None}, "wrong_field"),
    "extras_a_list": ({"extras": []}, "wrong_field"),
    "extras_text": ({"extras": MARKER}, "wrong_field"),
    "extras_false": ({"extras": False}, "wrong_field"),
}
_CONTACT = {"user_id": str(USER), "email": f"{MARKER}@example.com", "username": "alice"}
CONTACTS = {
    **UNREADABLE,
    "list": ([_CONTACT], "wrong_type"),
    "empty_object": ({}, "wrong_field"),
    "email_missing": ({"username": MARKER}, "wrong_field"),
    "email_null": ({**_CONTACT, "email": None}, "wrong_field"),
    "email_a_number": ({**_CONTACT, "email": 5}, "wrong_field"),
    "email_a_list": ({**_CONTACT, "email": [MARKER]}, "wrong_field"),
    "username_null": ({**_CONTACT, "username": None}, "wrong_field"),
}
USER_LISTS = {
    **UNREADABLE,
    "empty_object": ({}, "wrong_type"),
    "object": ({"items": [ID]}, "wrong_type"),
    "an_object_keyed_by_id": ({ID: True}, "wrong_type"),
    "one_id_not_in_a_list": (ID, "wrong_type"),
}


def _content(body: object) -> bytes:
    if body is None:
        return _nested_past_the_parser()
    return body if isinstance(body, bytes) else json.dumps(body).encode()


@contextlib.asynccontextmanager
async def _peers_answer(answers: dict[str, bytes]) -> AsyncIterator[list[httpx.Request]]:
    """Each peer path that ends with a key of `answers` answers 200 with its content;
    yields every request."""
    seen: list[httpx.Request] = []

    def _answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        [content] = [c for path, c in answers.items() if request.url.path.endswith(path)]
        return httpx.Response(200, content=content)

    async with internal_client_lifespan(transport=httpx.MockTransport(_answer)):
        yield seen


def _the_line(caplog, module: str) -> logging.LogRecord:
    """The one line `module` logged, after a check that no record holds the body."""
    assert MARKER not in caplog.text + repr([vars(r) for r in caplog.records])
    [line] = [r for r in caplog.records if r.name == f"app.{module}"]
    assert (line.levelname, line.exc_info) == ("WARNING", None)
    return line


# The preferences proxy, through its routes --------------------------------------------


@pytest.fixture
async def client():
    app.dependency_overrides[get_current_user_payload] = lambda: {"sub": str(USER), "role": "user"}
    app.dependency_overrides[get_bearer_credentials] = lambda: HTTPAuthorizationCredentials(
        scheme="Bearer", credentials="token"
    )
    # A status the app answers, a 500 included, is what these tests see.
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest.mark.parametrize("method", ["GET", "PUT"])
@pytest.mark.parametrize(("body", "reason"), PREFERENCES.values(), ids=PREFERENCES)
async def test_the_proxy_answers_503_and_writes_nothing(client, caplog, method, body, reason):
    """A write over a read that could not be used would store the defaults over the
    user's own choices, so nothing is sent."""
    update = {"json": {"events": {"reservation.completed": False}}} if method == "PUT" else {}
    async with _peers_answer({"/preferences": _content(body)}) as seen:
        resp = await client.request(method, "/notifications/preferences", **update)
    assert (resp.status_code, resp.json()) == (
        503,
        {"detail": "user-profile answer could not be read"},
    )
    assert [r.method for r in seen] == ["GET"]
    line = _the_line(caplog, "routers.notifications")
    assert (line.action, line.reason) == ("prefs_read_malformed", reason)


async def test_a_user_with_nothing_stored_still_reads_the_defaults(client):
    """The control: user-profile's honest answer for a new user is an empty `extras`."""
    async with _peers_answer({"/preferences": b'{"extras": {}}'}):
        resp = await client.get("/notifications/preferences")
    assert resp.status_code == 200
    assert resp.json()["channels"] == {
        "in_app": True,
        "email": False,
        "chat": False,
        "webhook": False,
    }


# The consumer's reads -----------------------------------------------------------------


@pytest.mark.parametrize(("body", "reason"), PREFERENCES.values(), ids=PREFERENCES)
async def test_the_consumer_reads_the_defaults_once_and_asks_again(caplog, body, reason):
    prefs = PreferencesClient(base_url="http://user-profile", internal_token="t")
    async with _peers_answer({"/internal": _content(body)}):
        assert await prefs.get(USER) == NotificationPreferences.with_defaults(None)
    line = _the_line(caplog, "services.preferences_client")
    assert (line.action, line.reason) == ("prefs_fetch_malformed", reason)
    stored = _content({"extras": {"notifications": _OPTED_OUT}})
    async with _peers_answer({"/internal": stored}):
        assert (await prefs.get(USER)).channel_enabled("in_app") is False


@pytest.mark.parametrize(("body", "reason"), CONTACTS.values(), ids=CONTACTS)
async def test_a_contact_that_cannot_be_used_is_none_and_asked_again(caplog, body, reason):
    contacts = ContactClient(base_url="http://auth", internal_token="t")
    async with _peers_answer({"/contact": _content(body)}):
        assert await contacts.get(USER) is None
    line = _the_line(caplog, "services.contact_client")
    assert (line.action, line.reason) == ("contact_fetch_malformed", reason)
    async with _peers_answer({"/contact": _content(_CONTACT)}):
        contact = await contacts.get(USER)
    assert (contact.email, contact.username) == (_CONTACT["email"], "alice")


@pytest.mark.parametrize(("body", "reason"), USER_LISTS.values(), ids=USER_LISTS)
async def test_an_admin_list_that_cannot_be_used_is_empty_and_asked_again(caplog, body, reason):
    admins = AdminListClient(base_url="http://auth", internal_token="t")
    async with _peers_answer({"/admins": _content(body)}):
        assert await admins.list_admins() == []
    line = _the_line(caplog, "services.health_recipients")
    assert (line.action, line.reason) == ("admin_fetch_malformed", reason)
    async with _peers_answer({"/admins": _content([ID])}):
        assert await admins.list_admins() == [uuid.UUID(ID)]


@pytest.mark.parametrize(("body", "reason"), USER_LISTS.values(), ids=USER_LISTS)
async def test_a_holder_list_that_cannot_be_used_costs_only_the_holders(
    caplog, monkeypatch, body, reason
):
    monkeypatch.setattr(settings, "internal_api_token", "t")
    admins = AdminListClient(base_url="http://auth", internal_token="t")
    monkeypatch.setattr(health_recipients, "_admin_client", admins)
    answers = {"/admins": _content([ID]), "/active-users": _content(body)}
    async with _peers_answer(answers):
        assert await resolve_health_recipients(uuid.uuid4()) == [uuid.UUID(ID)]
    line = _the_line(caplog, "services.health_recipients")
    assert (line.action, line.reason) == ("holders_fetch_malformed", reason)


@pytest.mark.parametrize("path", ["/admins", "/active-users"])
async def test_an_entry_that_is_no_uuid_string_is_skipped_and_the_rest_kept(monkeypatch, path):
    """A number whose text reads as a UUID included: it names nobody."""
    monkeypatch.setattr(settings, "internal_api_token", "t")
    admins = AdminListClient(base_url="http://auth", internal_token="t")
    monkeypatch.setattr(health_recipients, "_admin_client", admins)
    mixed = _content([NUMBER, None, MARKER, [ID], ID.upper(), ID])
    async with _peers_answer({"/admins": b"[]", "/active-users": b"[]", path: mixed}):
        assert await resolve_health_recipients(uuid.uuid4()) == [uuid.UUID(ID)]


# An event, end to end through the consumer --------------------------------------------


@pytest.mark.parametrize("body", [b for b, _ in PREFERENCES.values()], ids=PREFERENCES)
async def test_an_event_is_delivered_in_app_and_acked_on_such_preferences(body):
    """Before issue #2256 most of these raised in the handler, so the event was retried
    and, at the fifth delivery, dead-lettered."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    event = {
        "event": "reservation.created",
        "user_id": str(USER),
        "device_ids": [ID],
        "end_time": "2026-04-21T00:00:00+00:00",
    }
    metadata = MagicMock(num_delivered=1, stream="HERD_RESERVATIONS")
    metadata.sequence.stream = 7
    message = MagicMock(
        data=json.dumps(event).encode(), metadata=metadata, ack=AsyncMock(), nak=AsyncMock()
    )
    set_preferences_client(PreferencesClient(base_url="http://user-profile", internal_token="t"))
    try:
        async with _peers_answer({"/internal": _content(body)}):
            outcome = await nats_consumer.process_message(
                message, AsyncMock(), nats_consumer.handle_event, sessions
            )
        async with sessions() as session:
            rows = (await session.execute(select(Notification.user_id))).scalars().all()
    finally:
        set_preferences_client(None)
        await engine.dispose()
    assert (outcome, rows) == ("ack", [USER])
