"""Issue #2153: a notification names its reservation to its owner by its purpose.

The purpose is read from reservations when the text is built (INTEG-ROUTE-10), shown
only on the channels the recipient alone reads, and never required: with no answer the
text is the one of before. The stand-in for the read is the `reservation_names_read`
fixture in conftest, which takes the place of the HTTP call itself.
"""

import asyncio
import json
import logging
import time
import uuid
from email import message_from_string
from unittest.mock import MagicMock, patch

import httpx
import pytest
from app.database import Base
from app.models.notification import Notification
from app.schemas.preferences import NotificationPreferences
from app.services import event_router, nats_consumer
from app.services.contact_client import UserContact, set_contact_client
from app.services.preferences_client import set_preferences_client
from herd_common import reservation_names
from herd_common.reservation_names import PURPOSE_NAME_MAX_LENGTH
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

RID = "0f1e2d3c-1111-2222-3333-444455556666"
OWNER = "0a0a0a0a-1111-2222-3333-444455556666"
PURPOSE = "Core switch soak"

NAMING = {
    "reservation.failed": (
        {"device_ids": ["d1", "d2"]},
        "for 2 devices failed.",
    ),
    "reservation.wiring_refused": (
        {"reason": "other"},
        "is active, but its wiring was not set up: its topology could not be wired as "
        "drawn. Open its Wiring tab to see what to do.",
    ),
    "reservation.wiring_unblocked": (
        {},
        "is no longer blocked: HERD is now setting up its wiring. Its Wiring tab shows "
        "the progress.",
    ),
}
NOT_NAMING = [
    "reservation.created",
    "reservation.cancelled",
    "reservation.completed",
    "reservation.expiring_soon",
]


def _event(name: str, **more) -> dict:
    fields = NAMING[name][0] if name in NAMING else {"device_ids": ["d1"]}
    return {"event": name, "reservation_id": RID, "user_id": OWNER, **fields, **more}


def _row(**more) -> dict:
    return {
        "id": RID,
        "user_id": OWNER,
        "owner_name": "alice",
        "purpose": PURPOSE,
        "device_ids": ["11111111-1111-2222-3333-444455556666"],
        **more,
    }


def _answer(read, body, status: int = 200) -> None:
    read.side_effect = None
    read.return_value = httpx.Response(status, content=json.dumps(body))


async def _one(event: dict):
    (message,) = await event_router.build_messages(event)
    return message


@pytest.mark.parametrize("name", sorted(NAMING))
async def test_the_owner_reads_the_purpose_then_the_short_id(name, reservation_names_read):
    _answer(reservation_names_read, [_row()])
    message = await _one(_event(name))
    assert message.private_body == f'Reservation "{PURPOSE}" (0f1e2d3c) {NAMING[name][1]}'
    # A channel others read keeps the text with the short id alone.
    assert message.body == f"Reservation 0f1e2d3c {NAMING[name][1]}"
    # The purpose is not put into the data the bell's API and the webhook carry.
    assert message.data == _event(name)


@pytest.mark.parametrize("name", sorted(NAMING))
async def test_one_bounded_read_with_the_internal_token(name, reservation_names_read):
    _answer(reservation_names_read, [_row()])
    await _one(_event(name))
    reservation_names_read.assert_awaited_once()
    args, kwargs = reservation_names_read.call_args
    assert args == ("http://reservations:8000", "POST", "/internal/names")
    assert kwargs["json_body"] == {"reservation_ids": [RID]}
    assert kwargs["auth"].token == "test-internal-token"
    assert kwargs["timeout"] == reservation_names.NAMES_READ_DEADLINE_SECONDS == 2.0


@pytest.mark.parametrize("name", NOT_NAMING)
async def test_an_event_whose_text_names_no_reservation_reads_nothing(name, reservation_names_read):
    message = await _one(_event(name))
    assert reservation_names_read.await_count == 0
    assert message.private_body == message.body


@pytest.mark.parametrize("name", sorted(NAMING))
@pytest.mark.parametrize(
    ("body", "status"),
    [
        ([], 200),
        ([_row(purpose=None)], 200),
        ([_row(purpose=" \n\t ")], 200),
        ([_row(purpose="\u200b\u200d")], 200),
        ([_row(user_id=str(uuid.uuid4()))], 200),
        ([_row(id=str(uuid.uuid4()))], 200),
        ([{"id": RID, "purpose": PURPOSE}], 200),
        ({"detail": PURPOSE}, 200),
        ({"detail": "Invalid internal token"}, 403),
        ({"detail": "Internal Server Error"}, 500),
    ],
    ids=[
        "gone",
        "no purpose",
        "blank purpose",
        "a purpose of zero-width characters",
        "another user's",
        "another reservation",
        "a field missing",
        "not a list",
        "refused",
        "failing",
    ],
)
async def test_without_a_purpose_the_text_is_the_short_id_alone(
    name, body, status, reservation_names_read
):
    _answer(reservation_names_read, body, status)
    message = await _one(_event(name))
    assert message.private_body == f"Reservation 0f1e2d3c {NAMING[name][1]}"


@pytest.mark.parametrize("name", sorted(NAMING))
async def test_an_unreachable_reservations_costs_the_purpose_and_nothing_else(
    name, reservation_names_read, caplog
):
    with caplog.at_level(logging.WARNING):
        message = await _one(_event(name))
    assert message.private_body == f"Reservation 0f1e2d3c {NAMING[name][1]}"
    assert reservation_names_read.await_count == 1
    (line,) = [r for r in caplog.records if r.action == "reservation_names_unavailable"]
    assert line.reason == "ConnectError"
    assert "reservations is down" not in line.getMessage()


async def test_a_read_that_hangs_is_given_up_at_the_deadline(reservation_names_read, monkeypatch):
    monkeypatch.setattr(reservation_names, "NAMES_READ_DEADLINE_SECONDS", 0.05)

    async def hang(*args, **kwargs):
        await asyncio.sleep(30)

    reservation_names_read.side_effect = hang
    started = time.monotonic()
    message = await _one(_event("reservation.failed"))
    assert time.monotonic() - started < 10
    assert message.private_body == "Reservation 0f1e2d3c for 2 devices failed."


@pytest.mark.parametrize("raw", [None, "", "r1", 7])
async def test_an_id_that_is_not_one_is_not_asked_about(raw, reservation_names_read):
    await _one(_event("reservation.failed", reservation_id=raw))
    assert reservation_names_read.await_count == 0


async def test_a_burst_of_failures_reads_once_for_each_and_never_again(reservation_names_read):
    _answer(reservation_names_read, [])
    for _ in range(50):
        await _one(_event("reservation.failed", reservation_id=str(uuid.uuid4())))
    assert reservation_names_read.await_count == 50


async def test_a_burst_while_reservations_does_not_answer_reads_once_until_the_pause_ends(
    reservation_names_read, monkeypatch
):
    """The consumer handles one message at a time: only the first of the burst waits, all
    are made with the short id alone, and the first after the pause has its purpose."""
    now = 0.0
    monkeypatch.setattr(
        event_router, "_names_read_pause", reservation_names.NamesReadPause(clock=lambda: now)
    )
    monkeypatch.setattr(reservation_names, "NAMES_READ_DEADLINE_SECONDS", 0.05)

    async def hang(*args, **kwargs):
        await asyncio.sleep(30)

    reservation_names_read.side_effect = hang
    names = sorted(NAMING)
    started = time.monotonic()
    for i in range(30):
        name = names[i % 3]
        assert (await _one(_event(name))).private_body == f"Reservation 0f1e2d3c {NAMING[name][1]}"
    assert time.monotonic() - started < 10
    assert reservation_names_read.await_count == 1

    _answer(reservation_names_read, [_row()])
    now = 29.9
    assert PURPOSE not in (await _one(_event("reservation.failed"))).private_body
    assert reservation_names_read.await_count == 1
    now = 30.0
    assert PURPOSE in (await _one(_event("reservation.failed"))).private_body
    assert reservation_names_read.await_count == 2


async def test_an_answer_that_names_nothing_starts_no_pause(reservation_names_read):
    _answer(reservation_names_read, {"detail": "Internal Server Error"}, 500)
    assert PURPOSE not in (await _one(_event("reservation.failed"))).private_body
    _answer(reservation_names_read, [_row()])
    assert PURPOSE in (await _one(_event("reservation.failed"))).private_body


@pytest.mark.parametrize("name", sorted(NAMING))
async def test_the_longest_purpose_leaves_a_body_its_column_holds(name, reservation_names_read):
    _answer(reservation_names_read, [_row(purpose="p" * 2000)])
    body = (await _one(_event(name))).private_body
    assert "p" * (PURPOSE_NAME_MAX_LENGTH - 3) + '..."' in body
    assert "p" * (PURPOSE_NAME_MAX_LENGTH - 2) not in body
    assert len(body) < Notification.__table__.c.body.type.length


async def test_no_event_text_beside_the_purpose_reaches_the_body(reservation_names_read):
    _answer(reservation_names_read, [_row()])
    message = await _one(
        _event(
            "reservation.failed",
            purpose="payload purpose",
            error="Traceback: password=hunter2",
            purpose_category="benchmark",
        )
    )
    assert message.private_body == f'Reservation "{PURPOSE}" (0f1e2d3c) for 2 devices failed.'


# --- through the consumer, on every channel ----------------------------------------

_engine = create_async_engine("sqlite+aiosqlite:///:memory:")
_SessionLocal = async_sessionmaker(_engine, expire_on_commit=False)


@pytest.fixture
async def _db():
    async with _engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with _engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


def _encoded(body) -> bytes:
    return json.dumps(body).encode()


class _Everything:
    async def get(self, user_id):
        return NotificationPreferences.with_defaults(
            {"channels": {"in_app": True, "email": True, "chat": True, "webhook": True}}
        )


class _Contact:
    async def get(self, user_id):
        return UserContact(user_id=user_id, email="alice@example.com", username="alice")


@pytest.fixture
def _channels(monkeypatch):
    from app.config import settings

    for key, value in {
        "smtp_host": "smtp.test",
        "email_from": "herd@example.com",
        "smtp_use_tls": False,
        "chat_webhook_url": "http://chat.test/hook",
        "outbound_webhook_url": "http://hook.test/in",
        "webhook_signing_secret": "s",
    }.items():
        monkeypatch.setattr(settings, key, value)
    set_preferences_client(_Everything())
    set_contact_client(_Contact())
    yield
    set_preferences_client(None)
    set_contact_client(None)


@pytest.mark.parametrize("reachable", [True, False])
async def test_the_bell_and_the_email_say_the_purpose_and_no_shared_channel_does(
    _db, _channels, reservation_names_read, reachable
):
    purpose = "Core soak\nBcc: mallory@example.com"
    if reachable:
        _answer(reservation_names_read, [_row(purpose=purpose)])
    posted: list[bytes] = []

    async def post(self, url, *, json=None, content=None, **kwargs):
        posted.append(content or _encoded(json))
        return httpx.Response(200, request=httpx.Request("POST", url))

    smtp = MagicMock()
    with (
        patch("app.services.dispatchers.email.smtplib.SMTP", smtp),
        patch("httpx.AsyncClient.post", post),
    ):
        await nats_consumer.handle_event(_event("reservation.failed"), _SessionLocal, "S:1")

    plain = "Reservation 0f1e2d3c for 2 devices failed."
    named = 'Reservation "Core soak Bcc: mallory@example.com" (0f1e2d3c) for 2 devices failed.'
    async with _SessionLocal() as session:
        (row,) = (await session.execute(select(Notification))).scalars()
    assert row.body == (named if reachable else plain)
    assert "purpose" not in row.data

    (sent,) = smtp.return_value.__enter__.return_value.send_message.call_args.args
    mail = message_from_string(sent.as_string())
    assert mail.get_content_type() == "text/plain"
    assert mail["Subject"] == "Reservation failed" and mail["Bcc"] is None
    assert sent.get_content().strip() == (named if reachable else plain)

    assert len(posted) == 2
    for body in posted:
        assert plain.encode() in body
        assert b"Core soak" not in body and b"alice@" not in body
