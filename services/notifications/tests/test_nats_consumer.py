import asyncio
import functools
import json
import logging
import sys
import types
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import herd_common.consumer_schema_gate as gate_module
import herd_common.jetstream as jetstream
import pytest
from app import main as main_module
from app.database import Base
from app.models.notification import Notification
from app.schemas.preferences import NotificationPreferences
from app.services import nats_consumer
from app.services.dispatchers.base import DispatchMessage
from app.services.preferences_client import PreferencesClient, set_preferences_client
from herd_common.jetstream import DurableSubscription, PermanentMessageError
from herd_common.outbox import event_dedupe_key
from herd_common.schema_init import SchemaInitOutcome, SchemaInitResult
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

TEST_DATABASE_URL = "sqlite+aiosqlite:///:memory:"

_engine = create_async_engine(TEST_DATABASE_URL, echo=False)
_SessionLocal = async_sessionmaker(_engine, expire_on_commit=False)


def _session_factory():
    class _Ctx:
        async def __aenter__(self):
            self._s = _SessionLocal()
            return self._s

        async def __aexit__(self, *args):
            await self._s.close()

    return _Ctx()


@pytest.fixture(autouse=True)
async def _db():
    async with _engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with _engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


class _StubPrefsClient(PreferencesClient):
    def __init__(self, prefs: NotificationPreferences):
        self._prefs = prefs

    async def get(self, user_id):
        return self._prefs

    def invalidate(self, user_id):
        pass


@pytest.fixture(autouse=True)
def _prefs_all_enabled():
    set_preferences_client(_StubPrefsClient(NotificationPreferences.with_defaults(None)))
    yield
    set_preferences_client(None)


class _StubDispatcher:
    def __init__(self, channel="in_app"):
        self.channel = channel
        self.sent: list[DispatchMessage] = []

    async def send(self, session_factory, message):
        self.sent.append(message)


class _FakeMsg:
    def __init__(
        self,
        data: bytes,
        num_delivered: int = 1,
        stream_seq: int | None = None,
        stream: str = "HERD_RESERVATIONS",
    ):
        self.data = data
        seq = type("Seq", (), {"stream": stream_seq}) if stream_seq is not None else None
        self.metadata = type(
            "M", (), {"num_delivered": num_delivered, "sequence": seq, "stream": stream}
        )
        self.ack = AsyncMock()
        self.nak = AsyncMock()


@pytest.mark.asyncio
async def test_handle_event_creates_in_app_notification():
    dispatcher = _StubDispatcher()
    event = {
        "event": "reservation.created",
        "user_id": str(uuid.uuid4()),
        "device_ids": [str(uuid.uuid4())],
        "end_time": "2026-04-21T00:00:00+00:00",
    }
    await nats_consumer.handle_event(event, _session_factory, dispatchers=[dispatcher])
    assert len(dispatcher.sent) == 1
    assert dispatcher.sent[0].event_type == "reservation.created"


@pytest.mark.asyncio
async def test_handle_event_respects_event_opt_out():
    set_preferences_client(
        _StubPrefsClient(
            NotificationPreferences(
                channels={"in_app": True}, events={"reservation.created": False}
            )
        )
    )
    dispatcher = _StubDispatcher()
    event = {
        "event": "reservation.created",
        "user_id": str(uuid.uuid4()),
        "device_ids": [],
        "end_time": "2026-04-21T00:00:00+00:00",
    }
    await nats_consumer.handle_event(event, _session_factory, dispatchers=[dispatcher])
    assert dispatcher.sent == []


@pytest.mark.asyncio
async def test_handle_event_respects_channel_opt_out():
    set_preferences_client(
        _StubPrefsClient(NotificationPreferences(channels={"in_app": False}, events={}))
    )
    dispatcher = _StubDispatcher()
    event = {
        "event": "reservation.cancelled",
        "user_id": str(uuid.uuid4()),
        "device_ids": [],
    }
    await nats_consumer.handle_event(event, _session_factory, dispatchers=[dispatcher])
    assert dispatcher.sent == []


@pytest.mark.asyncio
async def test_handle_event_delivers_failed_under_preferences_predating_the_key():
    """Issue #1077: a user whose stored preferences predate reservation.failed hears it."""
    stored = {
        "channels": {"in_app": True},
        "events": {
            "reservation.created": True,
            "reservation.updated": False,
            "reservation.cancelled": True,
            "reservation.completed": False,
            "device.health_transition": False,
            "reservation.expiring_soon": True,
        },
    }
    set_preferences_client(_StubPrefsClient(NotificationPreferences.with_defaults(stored)))
    dispatcher = _StubDispatcher()
    event = {
        "event": "reservation.failed",
        "reservation_id": str(uuid.uuid4()),
        "user_id": str(uuid.uuid4()),
        "device_ids": [str(uuid.uuid4())],
    }
    await nats_consumer.handle_event(event, _session_factory, dispatchers=[dispatcher])
    assert len(dispatcher.sent) == 1
    assert dispatcher.sent[0].event_type == "reservation.failed"
    assert dispatcher.sent[0].title == "Reservation failed"


@pytest.mark.asyncio
async def test_handle_event_failed_respects_opt_out():
    set_preferences_client(
        _StubPrefsClient(
            NotificationPreferences.with_defaults({"events": {"reservation.failed": False}})
        )
    )
    dispatcher = _StubDispatcher()
    event = {
        "event": "reservation.failed",
        "reservation_id": str(uuid.uuid4()),
        "user_id": str(uuid.uuid4()),
        "device_ids": [],
    }
    await nats_consumer.handle_event(event, _session_factory, dispatchers=[dispatcher])
    assert dispatcher.sent == []


@pytest.mark.asyncio
async def test_process_message_ack_on_success():
    payload = json.dumps(
        {
            "event": "reservation.created",
            "user_id": str(uuid.uuid4()),
            "device_ids": [],
            "end_time": "2026-04-21T00:00:00+00:00",
        }
    ).encode()
    msg = _FakeMsg(payload)
    js = AsyncMock()

    dispatcher = _StubDispatcher()

    async def _handler(event, sf, dedupe_key=None):
        await nats_consumer.handle_event(event, sf, dispatchers=[dispatcher])

    result = await nats_consumer.process_message(msg, js, _handler, _session_factory)
    assert result == "ack"
    msg.ack.assert_awaited_once()
    assert len(dispatcher.sent) == 1


@pytest.mark.asyncio
async def test_process_message_poison_goes_to_dlq():
    msg = _FakeMsg(b"not-json")
    js = AsyncMock()

    async def _handler(event, sf, dedupe_key=None):
        raise AssertionError("handler should not be called on poison msg")

    result = await nats_consumer.process_message(msg, js, _handler, _session_factory)
    assert result == "dlq"
    js.publish.assert_awaited_once()
    msg.ack.assert_awaited_once()


@pytest.mark.asyncio
async def test_process_message_nak_on_transient_error():
    payload = json.dumps(
        {
            "event": "reservation.created",
            "user_id": str(uuid.uuid4()),
            "device_ids": [],
            "end_time": None,
        }
    ).encode()
    msg = _FakeMsg(payload, num_delivered=1)
    js = AsyncMock()

    async def _handler(event, sf, dedupe_key=None):
        raise RuntimeError("transient")

    result = await nats_consumer.process_message(msg, js, _handler, _session_factory)
    assert result == "nak"
    # issue #895: the NAK must carry an explicit delay (schedule[num_delivered - 1]),
    # never a bare msg.nak(), which JetStream redelivers immediately.
    msg.nak.assert_awaited_once_with(delay=nats_consumer.NATS_NAK_BACKOFF_SECONDS[0])
    msg.ack.assert_not_awaited()


@pytest.mark.asyncio
async def test_process_message_nak_on_transient_error_third_delivery():
    payload = json.dumps(
        {
            "event": "reservation.created",
            "user_id": str(uuid.uuid4()),
            "device_ids": [],
            "end_time": None,
        }
    ).encode()
    msg = _FakeMsg(payload, num_delivered=3)
    js = AsyncMock()

    async def _handler(event, sf, dedupe_key=None):
        raise RuntimeError("transient")

    result = await nats_consumer.process_message(msg, js, _handler, _session_factory)
    assert result == "nak"
    msg.nak.assert_awaited_once_with(delay=nats_consumer.NATS_NAK_BACKOFF_SECONDS[2])
    msg.ack.assert_not_awaited()


@pytest.mark.asyncio
async def test_process_message_dlq_on_max_deliver_exhausted():
    payload = json.dumps(
        {
            "event": "reservation.created",
            "user_id": str(uuid.uuid4()),
            "device_ids": [],
            "end_time": None,
        }
    ).encode()
    msg = _FakeMsg(payload, num_delivered=nats_consumer.NATS_MAX_DELIVER)
    js = AsyncMock()

    async def _handler(event, sf, dedupe_key=None):
        raise RuntimeError("still failing")

    result = await nats_consumer.process_message(msg, js, _handler, _session_factory)
    assert result == "dlq"
    js.publish.assert_awaited_once()
    msg.ack.assert_awaited_once()


@pytest.mark.asyncio
async def test_process_message_poison_publishes_to_notifications_dlq_subject():
    """Poison messages route to the notifications-scoped DLQ, not the reservations DLQ."""
    msg = _FakeMsg(b"not-json-at-all")
    js = AsyncMock()

    async def _handler(event, sf, dedupe_key=None):
        pytest.fail("handler should not be called on poison msg")

    await nats_consumer.process_message(msg, js, _handler, _session_factory)
    js.publish.assert_awaited_once_with("herd.reservations.dlq.notifications", b"not-json-at-all")


@pytest.mark.asyncio
async def test_process_message_max_deliver_publishes_to_notifications_dlq_subject():
    """Exhausted messages route to the notifications-scoped DLQ with the original payload."""
    payload = json.dumps(
        {
            "event": "reservation.created",
            "user_id": str(uuid.uuid4()),
            "device_ids": [],
            "end_time": None,
        }
    ).encode()
    msg = _FakeMsg(payload, num_delivered=nats_consumer.NATS_MAX_DELIVER)
    js = AsyncMock()

    async def _handler(event, sf, dedupe_key=None):
        raise RuntimeError("persistent")

    await nats_consumer.process_message(msg, js, _handler, _session_factory)
    js.publish.assert_awaited_once_with("herd.reservations.dlq.notifications", payload)


@pytest.mark.asyncio
async def test_process_message_dlq_publish_failure_does_not_propagate():
    """If the DLQ publish itself fails we still ack so the loop keeps draining."""
    msg = _FakeMsg(b"bad")
    js = AsyncMock()
    js.publish.side_effect = RuntimeError("nats down")

    async def _handler(event, sf, dedupe_key=None):
        return None

    result = await nats_consumer.process_message(msg, js, _handler, _session_factory)
    assert result == "dlq"
    msg.ack.assert_awaited_once()


@pytest.mark.asyncio
async def test_handle_event_propagates_prefs_client_failure():
    """If the preferences client raises, the handler propagates so the caller can NAK."""

    class _BrokenPrefsClient(PreferencesClient):
        async def get(self, user_id):
            raise RuntimeError("user-profile unreachable")

        def invalidate(self, user_id):
            pass

    set_preferences_client(_BrokenPrefsClient())
    dispatcher = _StubDispatcher()
    event = {
        "event": "reservation.created",
        "user_id": str(uuid.uuid4()),
        "device_ids": [],
        "end_time": "2026-04-21T00:00:00+00:00",
    }
    with pytest.raises(RuntimeError):
        await nats_consumer.handle_event(event, _session_factory, dispatchers=[dispatcher])
    assert dispatcher.sent == []


@pytest.mark.asyncio
async def test_process_message_naks_when_prefs_client_fails():
    """End-to-end: prefs client failure should NAK the message (transient)."""

    class _BrokenPrefsClient(PreferencesClient):
        async def get(self, user_id):
            raise RuntimeError("user-profile unreachable")

        def invalidate(self, user_id):
            pass

    set_preferences_client(_BrokenPrefsClient())

    payload = json.dumps(
        {
            "event": "reservation.created",
            "user_id": str(uuid.uuid4()),
            "device_ids": [],
            "end_time": "2026-04-21T00:00:00+00:00",
        }
    ).encode()
    msg = _FakeMsg(payload, num_delivered=1)
    js = AsyncMock()

    async def _handler(event, sf, dedupe_key=None):
        await nats_consumer.handle_event(event, sf, dispatchers=[_StubDispatcher()])

    result = await nats_consumer.process_message(msg, js, _handler, _session_factory)
    assert result == "nak"
    msg.nak.assert_awaited_once_with(delay=nats_consumer.NATS_NAK_BACKOFF_SECONDS[0])
    js.publish.assert_not_awaited()


# --- issue #1822: a database refusal of a value of the row is permanent ---


class _Orig(Exception):
    pass


def _db_refusal(sqlstate: str) -> DBAPIError:
    orig = _Orig("value too long for type character varying(256)")
    orig.sqlstate = sqlstate
    return DBAPIError("INSERT INTO notifications ...", {}, orig)


class _RefusingDispatcher(_StubDispatcher):
    """Raises `_db_refusal(sqlstate)` for the users in `refuse`, records the rest."""

    def __init__(self, refuse, sqlstate="22001", channel="in_app"):
        super().__init__(channel)
        self.refuse = set(refuse)
        self.sqlstate = sqlstate
        self.attempted: list[uuid.UUID] = []

    async def send(self, session_factory, message):
        self.attempted.append(message.user_id)
        if message.user_id in self.refuse:
            raise _db_refusal(self.sqlstate)
        await super().send(session_factory, message)


def _health_payload() -> dict:
    return {
        "event": "device.health_transition",
        "device_id": str(uuid.uuid4()),
        "device_name": "sw-01",
        "new_status": "UNREACHABLE",
        "transition_kind": "bad_news",
        "consecutive_failures": 3,
    }


@pytest.fixture
def three_recipients(monkeypatch):
    users = [uuid.uuid4(), uuid.uuid4(), uuid.uuid4()]
    monkeypatch.setattr(
        nats_consumer.event_router, "resolve_health_recipients", AsyncMock(return_value=users)
    )
    set_preferences_client(
        _StubPrefsClient(
            NotificationPreferences.with_defaults({"channels": {"in_app": True, "email": True}})
        )
    )
    return users


@pytest.mark.parametrize("refused_index", [0, 1, 2])
async def test_a_refused_write_costs_only_that_recipients_channel(
    three_recipients, refused_index, caplog
):
    users = three_recipients
    in_app = _RefusingDispatcher(refuse=[users[refused_index]])
    email = _StubDispatcher("email")

    with caplog.at_level(logging.ERROR, logger=nats_consumer.logger.name):
        with pytest.raises(PermanentMessageError) as caught:
            await nats_consumer.handle_event(
                _health_payload(), _session_factory, "k-1", dispatchers=[in_app, email]
            )

    assert str(caught.value) == nats_consumer.REFUSED_BY_DATABASE_TEXT
    assert in_app.attempted == users
    assert [m.user_id for m in in_app.sent] == [u for u in users if u != users[refused_index]]
    assert [m.user_id for m in email.sent] == users
    [record] = [r for r in caplog.records if r.name == nats_consumer.logger.name]
    assert (record.action, record.channel, record.user_id, record.sqlstate) == (
        "notification_refused_by_database",
        "in_app",
        str(users[refused_index]),
        "22001",
    )
    # Never the error text: the fake refusal's text names the column type, and no
    # attribute of the record (message, args, extras) carries it.
    assert "character varying" in str(_db_refusal("22001"))
    assert not any("character varying" in str(v) for v in vars(record).values())


@pytest.mark.parametrize("sqlstate", ["22001", "22021", "22P05", "22003"])
async def test_every_data_exception_is_permanent(three_recipients, sqlstate):
    in_app = _RefusingDispatcher(refuse=three_recipients, sqlstate=sqlstate)
    with pytest.raises(PermanentMessageError):
        await nats_consumer.handle_event(
            _health_payload(), _session_factory, "k-1", dispatchers=[in_app]
        )
    assert in_app.attempted == three_recipients


@pytest.mark.parametrize("sqlstate", ["08006", "40001", "57P01", "23502"])
async def test_another_database_error_propagates_at_once(three_recipients, sqlstate):
    """Not class 22: raised as before, so the message is retried; the loop stops at
    the recipient that failed (the later ones are reached on the redelivery)."""
    users = three_recipients
    in_app = _RefusingDispatcher(refuse=[users[1]], sqlstate=sqlstate)
    email = _StubDispatcher("email")
    with pytest.raises(DBAPIError):
        await nats_consumer.handle_event(
            _health_payload(), _session_factory, "k-1", dispatchers=[in_app, email]
        )
    assert in_app.attempted == users[:2]
    assert [m.user_id for m in email.sent] == users[:1]


async def test_a_refused_delivery_is_dead_lettered_on_its_first_delivery(three_recipients):
    msg = _FakeMsg(json.dumps(_health_payload()).encode(), num_delivered=1)
    js = AsyncMock()
    in_app = _RefusingDispatcher(refuse=three_recipients[:1])

    result = await nats_consumer.process_message(
        msg,
        js,
        functools.partial(nats_consumer.handle_event, dispatchers=[in_app]),
        _session_factory,
        dlq_subject=nats_consumer.HEALTH_DLQ_SUBJECT,
    )

    assert result == "dlq"
    js.publish.assert_awaited_once_with(nats_consumer.HEALTH_DLQ_SUBJECT, msg.data)
    msg.ack.assert_awaited_once()
    msg.nak.assert_not_awaited()
    assert [m.user_id for m in in_app.sent] == three_recipients[1:]


# --- idempotency: dedupe key resolution (outbox event_id, issue #21) ---


def test_dedupe_key_prefers_payload_event_id():
    # With a stamped event_id the key is the stable id, regardless of sequence.
    eid = str(uuid.uuid4())
    msg = _FakeMsg(b"{}", stream_seq=42, stream="HERD_RESERVATIONS")
    assert event_dedupe_key({"event": "reservation.created", "event_id": eid}, msg) == eid


def test_dedupe_key_falls_back_to_stream_and_sequence():
    # No event_id (a pre-outbox event): fall back to "<stream>:<sequence>".
    msg = _FakeMsg(b"{}", stream_seq=42, stream="HERD_RESERVATIONS")
    assert event_dedupe_key({"event": "reservation.created"}, msg) == "HERD_RESERVATIONS:42"


def test_dedupe_key_none_when_no_event_id_and_no_sequence():
    # The default _FakeMsg has no sequence metadata (non-JetStream stub).
    assert event_dedupe_key({"event": "reservation.created"}, _FakeMsg(b"{}")) is None


@pytest.mark.asyncio
async def test_redelivered_message_creates_one_notification():
    """Processing the same JetStream message twice (same stream sequence)
    persists a single notification row; the redelivery is deduped."""
    user_id = str(uuid.uuid4())
    payload = json.dumps(
        {
            "event": "reservation.created",
            "user_id": user_id,
            "device_ids": [str(uuid.uuid4())],
            "end_time": "2026-04-21T00:00:00+00:00",
        }
    ).encode()
    js = AsyncMock()

    # Same stream sequence on both deliveries (a redelivery, not a new publish).
    first = _FakeMsg(payload, num_delivered=1, stream_seq=7)
    second = _FakeMsg(payload, num_delivered=2, stream_seq=7)

    assert (
        await nats_consumer.process_message(first, js, nats_consumer.handle_event, _session_factory)
        == "ack"
    )
    assert (
        await nats_consumer.process_message(
            second, js, nats_consumer.handle_event, _session_factory
        )
        == "ack"
    )

    async with _SessionLocal() as session:
        rows = (
            (
                await session.execute(
                    select(Notification).where(Notification.user_id == uuid.UUID(user_id))
                )
            )
            .scalars()
            .all()
        )
    assert len(rows) == 1
    assert rows[0].dedupe_key == "HERD_RESERVATIONS:7"


@pytest.mark.asyncio
async def test_republished_event_same_id_new_sequence_dedupes_to_one():
    """The outbox property (issue #21): two deliveries carrying the same payload
    `event_id` but DIFFERENT stream sequences (a relay republish after an outage
    lands the event under a new JetStream sequence) collapse to a single
    notification row, because dedup now keys on the stable event_id."""
    user_id = str(uuid.uuid4())
    event_id = str(uuid.uuid4())
    payload = json.dumps(
        {
            "event": "reservation.created",
            "event_id": event_id,
            "user_id": user_id,
            "device_ids": [str(uuid.uuid4())],
            "end_time": "2026-04-21T00:00:00+00:00",
        }
    ).encode()
    js = AsyncMock()

    # Different stream sequences: a pre-outbox <stream>:<seq> key would treat
    # these as two distinct messages and create two rows.
    first = _FakeMsg(payload, num_delivered=1, stream_seq=7)
    second = _FakeMsg(payload, num_delivered=1, stream_seq=99)

    assert (
        await nats_consumer.process_message(first, js, nats_consumer.handle_event, _session_factory)
        == "ack"
    )
    assert (
        await nats_consumer.process_message(
            second, js, nats_consumer.handle_event, _session_factory
        )
        == "ack"
    )

    async with _SessionLocal() as session:
        rows = (
            (
                await session.execute(
                    select(Notification).where(Notification.user_id == uuid.UUID(user_id))
                )
            )
            .scalars()
            .all()
        )
    assert len(rows) == 1
    # The row is keyed on the stable event_id, not the stream sequence.
    assert rows[0].dedupe_key == event_id


@pytest.mark.asyncio
async def test_no_event_id_falls_back_to_stream_sequence_key():
    """Backward compat: a pre-outbox event (no `event_id`) is keyed on
    "<stream>:<sequence>", so two deliveries at different sequences are treated
    as distinct messages and each persists its own row."""
    user_id = str(uuid.uuid4())
    payload = json.dumps(
        {
            "event": "reservation.created",
            "user_id": user_id,
            "device_ids": [str(uuid.uuid4())],
            "end_time": "2026-04-21T00:00:00+00:00",
        }
    ).encode()
    js = AsyncMock()

    first = _FakeMsg(payload, num_delivered=1, stream_seq=7)
    second = _FakeMsg(payload, num_delivered=1, stream_seq=8)

    assert (
        await nats_consumer.process_message(first, js, nats_consumer.handle_event, _session_factory)
        == "ack"
    )
    assert (
        await nats_consumer.process_message(
            second, js, nats_consumer.handle_event, _session_factory
        )
        == "ack"
    )

    async with _SessionLocal() as session:
        rows = (
            (
                await session.execute(
                    select(Notification).where(Notification.user_id == uuid.UUID(user_id))
                )
            )
            .scalars()
            .all()
        )
    keys = sorted(r.dedupe_key for r in rows)
    assert keys == ["HERD_RESERVATIONS:7", "HERD_RESERVATIONS:8"]


# --- start_nats_consumer / stop_nats_consumer (connection + subscription wiring) ---


class _FakeApp:
    """Minimal stand-in for the FastAPI app: just an attribute bag for state."""

    def __init__(self):
        self.state = types.SimpleNamespace()


class _FakeNatsTimeout(Exception):
    """Stand-in for nats.errors.TimeoutError, raised by an idle fetch()."""


class _FakeSubscription:
    """A JetStream pull subscription whose `fetch()` returns a fixed list once,
    then raises TimeoutError forever (mirrors an idle pull consumer that the
    loop keeps polling until the test cancels it)."""

    def __init__(self, msgs):
        self._msgs = list(msgs)
        self._drained = False
        self.batch_calls = []

    async def fetch(self, batch, timeout=None):
        self.batch_calls.append(batch)
        if not self._drained and self._msgs:
            self._drained = True
            return self._msgs
        # Yield to the event loop before raising: the real fetch blocks for
        # `timeout`, so without a sleep here the consumer loop would busy-spin and
        # starve the test's own await points.
        await asyncio.sleep(0.02)
        raise _FakeNatsTimeout()


async def _fake_ensure_stream_exists(js, *, name, subjects):
    """Stand-in for herd_common.jetstream.ensure_stream_exists in these tests:
    calls straight through to the fake JetStream's add_stream(name, subjects),
    so existing assertions on _FakeJetStream.added_streams / add_stream_error
    keep exercising the same call site without depending on the real helper's
    stream_info-first internals.
    """
    await js.add_stream(name, subjects)


class _FakeJetStream:
    def __init__(self, subs_by_subject=None, add_stream_error=False):
        self._subs = subs_by_subject or {}
        self.added_streams = []
        self.subscribe_calls = []
        self.add_consumer_calls = []
        # Every add_consumer and pull_subscribe as (operation, durable), in the
        # order they happened. The two lists above cannot say which came first.
        self.durable_calls = []
        self.published = []
        self._add_stream_error = add_stream_error

    async def add_stream(self, name, subjects):
        if self._add_stream_error:
            raise RuntimeError("stream exists / cannot update")
        self.added_streams.append((name, tuple(subjects)))

    async def add_consumer(self, stream, config):
        # issue #895: herd_common.jetstream.ensure_consumer calls this to
        # create-or-update the durable BEFORE pull_subscribe binds to it.
        # The durable is read NOW: the config object may be shared between durables.
        self.add_consumer_calls.append(
            {"stream": stream, "config": config, "durable": config.durable_name}
        )
        self.durable_calls.append(("add_consumer", config.durable_name))

    async def pull_subscribe(self, subject_pattern, durable, config):
        self.subscribe_calls.append(
            {"subject": subject_pattern, "durable": durable, "config": config}
        )
        self.durable_calls.append(("pull_subscribe", durable))
        return self._subs.get(subject_pattern, _FakeSubscription([]))

    async def publish(self, subject, payload):
        self.published.append((subject, payload))


class _FakeNatsConn:
    def __init__(self, js):
        self._js = js
        self.closed = False
        self.drained = False
        # herd_common.jetstream.connect_nats sets the reconnect cap here.
        self.options = {}

    def jetstream(self):
        return self._js

    async def close(self):
        self.closed = True

    async def drain(self):
        self.drained = True


def _install_fake_nats(monkeypatch, connect_impl):
    """Inject fake `nats` and `nats.js.api` modules so the in-function imports
    in start_nats_consumer resolve to our stubs (no real broker)."""
    fake_nats = types.ModuleType("nats")
    fake_nats.connect = connect_impl
    fake_js = types.ModuleType("nats.js")
    fake_js_api = types.ModuleType("nats.js.api")
    fake_errors = types.ModuleType("nats.errors")
    fake_errors.TimeoutError = _FakeNatsTimeout
    fake_nats.errors = fake_errors

    class _ConsumerConfig:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    fake_js_api.ConsumerConfig = _ConsumerConfig
    monkeypatch.setitem(sys.modules, "nats", fake_nats)
    monkeypatch.setitem(sys.modules, "nats.js", fake_js)
    monkeypatch.setitem(sys.modules, "nats.js.api", fake_js_api)
    monkeypatch.setitem(sys.modules, "nats.errors", fake_errors)
    return _ConsumerConfig


@pytest.mark.asyncio
async def test_start_nats_consumer_wires_both_subscriptions(monkeypatch):
    js = _FakeJetStream()
    conn = _FakeNatsConn(js)

    async def _connect(url, **kwargs):
        return conn

    _install_fake_nats(monkeypatch, _connect)
    monkeypatch.setattr(jetstream, "ensure_stream_exists", _fake_ensure_stream_exists)

    app = _FakeApp()
    await nats_consumer.start_nats_consumer(app)
    try:
        # Both streams created, both durable consumers subscribed.
        assert (nats_consumer.NATS_STREAM, (nats_consumer.NATS_SUBJECT_PATTERN,)) in (
            js.added_streams
        )
        assert (nats_consumer.HEALTH_STREAM, (nats_consumer.HEALTH_SUBJECT_PATTERN,)) in (
            js.added_streams
        )
        durables = {c["durable"] for c in js.subscribe_calls}
        assert durables == {nats_consumer.NATS_DURABLE, nats_consumer.HEALTH_DURABLE}
        # issue #895: each durable is created-or-updated (add_consumer, through
        # ensure_consumer) exactly once and BEFORE the one pull_subscribe that
        # binds to it. pull_subscribe binds to whatever config an existing
        # durable already has, so the reverse order would leave a stale config
        # in force. Read from ONE ordered log: separate per-call lists hold
        # the same entries whichever call came first.
        for durable in (nats_consumer.NATS_DURABLE, nats_consumer.HEALTH_DURABLE):
            assert [op for op, name in js.durable_calls if name == durable] == [
                "add_consumer",
                "pull_subscribe",
            ], js.durable_calls
        # Neither config carries a `backoff` (a real object attribute here, not
        # just a kwargs entry, so accessing it directly proves ensure_consumer
        # built it that way).
        assert len(js.add_consumer_calls) == 2
        # Each durable is created on ITS stream. A membership check over the two
        # streams holds with them exchanged, so the pairing is asserted whole.
        assert {c["durable"]: c["stream"] for c in js.add_consumer_calls} == {
            nats_consumer.NATS_DURABLE: nats_consumer.NATS_STREAM,
            nats_consumer.HEALTH_DURABLE: nats_consumer.HEALTH_STREAM,
        }
        add_consumer_durables = {c["config"].durable_name for c in js.add_consumer_calls}
        assert add_consumer_durables == {nats_consumer.NATS_DURABLE, nats_consumer.HEALTH_DURABLE}
        for call in js.add_consumer_calls:
            assert not getattr(call["config"], "backoff", None)
            assert call["config"].kwargs.get("ack_wait") == nats_consumer.NATS_ACK_WAIT_SECONDS
            assert "backoff" not in call["config"].kwargs
        # Both background loop tasks are running.
        assert not app.state.nats_consumer_task.done()
        assert not app.state.nats_health_consumer_task.done()
        assert app.state.nats is conn
    finally:
        await nats_consumer.stop_nats_consumer(app)

    assert app.state.nats_consumer_task.cancelled()
    assert conn.closed


@pytest.mark.asyncio
async def test_start_nats_consumer_loop_processes_a_message(monkeypatch):
    """A message delivered on the subscription is run through process_message,
    which dispatches an in-app notification and acks."""
    user_id = str(uuid.uuid4())
    payload = json.dumps(
        {
            "event": "reservation.created",
            "user_id": user_id,
            "device_ids": [str(uuid.uuid4())],
            "end_time": "2026-04-21T00:00:00+00:00",
        }
    ).encode()
    msg = _FakeMsg(payload, stream_seq=11)

    res_sub = _FakeSubscription([msg])
    js = _FakeJetStream(subs_by_subject={nats_consumer.NATS_SUBJECT_PATTERN: res_sub})
    conn = _FakeNatsConn(js)

    async def _connect(url, **kwargs):
        return conn

    _install_fake_nats(monkeypatch, _connect)
    monkeypatch.setattr(jetstream, "ensure_stream_exists", _fake_ensure_stream_exists)

    # The session factory built inside start_nats_consumer imports
    # AsyncSessionLocal from app.database; point it at this suite's in-memory
    # engine so the dispatched row lands in the DB we then query.
    import app.database as app_db

    monkeypatch.setattr(app_db, "AsyncSessionLocal", _SessionLocal)

    app = _FakeApp()
    await nats_consumer.start_nats_consumer(app)
    try:
        # Let the loop task pull and process the single queued message.
        for _ in range(100):
            await asyncio.sleep(0.01)
            if msg.ack.await_count:
                break
        msg.ack.assert_awaited_once()
    finally:
        await nats_consumer.stop_nats_consumer(app)

    async with _SessionLocal() as session:
        rows = (
            (
                await session.execute(
                    select(Notification).where(Notification.user_id == uuid.UUID(user_id))
                )
            )
            .scalars()
            .all()
        )
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_start_nats_consumer_loop_fetches_one_message_at_a_time(monkeypatch):
    """Pins the issue #648 fix: the consumer loop must call fetch with batch == 1
    on every call, never a larger batch.

    nats-py's multi-message fetch (`_fetch_n`) holds already-received messages
    until the batch fills or the fetch's deadline expires, so a batch of 10 with
    fewer than 10 events in flight added up to NATS_FETCH_TIMEOUT_SECONDS of
    latency to every event before it was processed (measured on CI: a 4.995s
    hold stacked with a 4.74s outbox tick against a 10s test budget). The
    batch=1 path (`_fetch_one`) drains the client's pending queue and returns
    the first processable message immediately. If a future change reintroduces
    a batch > 1 here, it must first confront why #648 moved off it."""
    user_id = str(uuid.uuid4())
    payload = json.dumps(
        {
            "event": "reservation.created",
            "user_id": user_id,
            "device_ids": [str(uuid.uuid4())],
            "end_time": "2026-04-21T00:00:00+00:00",
        }
    ).encode()
    msg = _FakeMsg(payload, stream_seq=12)

    res_sub = _FakeSubscription([msg])
    js = _FakeJetStream(subs_by_subject={nats_consumer.NATS_SUBJECT_PATTERN: res_sub})
    conn = _FakeNatsConn(js)

    async def _connect(url, **kwargs):
        return conn

    _install_fake_nats(monkeypatch, _connect)
    monkeypatch.setattr(jetstream, "ensure_stream_exists", _fake_ensure_stream_exists)

    import app.database as app_db

    monkeypatch.setattr(app_db, "AsyncSessionLocal", _SessionLocal)

    app = _FakeApp()
    await nats_consumer.start_nats_consumer(app)
    try:
        for _ in range(100):
            await asyncio.sleep(0.01)
            if msg.ack.await_count:
                break
        msg.ack.assert_awaited_once()
        # A few more idle-fetch cycles so we have several recorded calls, not
        # just the one that returned the message.
        await asyncio.sleep(0.05)
    finally:
        await nats_consumer.stop_nats_consumer(app)

    assert res_sub.batch_calls, "fetch was never called"
    assert all(batch == 1 for batch in res_sub.batch_calls)


@pytest.mark.asyncio
async def test_start_nats_consumer_loop_swallows_unexpected_errors(monkeypatch):
    """If process_message itself raises, the loop logs and keeps draining rather
    than crashing the task."""
    bad_msg = _FakeMsg(b"{}", stream_seq=1)
    sub = _FakeSubscription([bad_msg])
    js = _FakeJetStream(subs_by_subject={nats_consumer.NATS_SUBJECT_PATTERN: sub})
    conn = _FakeNatsConn(js)

    async def _connect(url, **kwargs):
        return conn

    _install_fake_nats(monkeypatch, _connect)
    monkeypatch.setattr(jetstream, "ensure_stream_exists", _fake_ensure_stream_exists)

    async def _boom(*args, **kwargs):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(nats_consumer, "process_message", _boom)

    app = _FakeApp()
    await nats_consumer.start_nats_consumer(app)
    try:
        # Give the loop several turns to pull the message and hit the raising
        # process_message; the except arm must swallow it.
        for _ in range(10):
            await asyncio.sleep(0.01)
        # The loop task must still be alive (error swallowed, not propagated).
        assert not app.state.nats_consumer_task.done()
    finally:
        await nats_consumer.stop_nats_consumer(app)


@pytest.mark.asyncio
async def test_start_nats_consumer_tolerates_add_stream_failure(monkeypatch, caplog):
    """add_stream failing (stream already exists) is logged and the subscribe
    still proceeds. Issue #1418 pins the line: the class name only, and that
    the setup goes ahead."""
    js = _FakeJetStream(add_stream_error=True)
    conn = _FakeNatsConn(js)

    async def _connect(url, **kwargs):
        return conn

    _install_fake_nats(monkeypatch, _connect)
    monkeypatch.setattr(jetstream, "ensure_stream_exists", _fake_ensure_stream_exists)

    app = _FakeApp()
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        await nats_consumer.start_nats_consumer(app)
    try:
        # add_stream raised for both, but both subscriptions were still created.
        assert len(js.subscribe_calls) == 2
        assert _warnings(caplog) == [
            f"JetStream stream {stream} could not be checked or created (RuntimeError); "
            "the consumer setup on it goes ahead, and fails if the stream is missing"
            for stream in (nats_consumer.NATS_STREAM, nats_consumer.HEALTH_STREAM)
        ]
    finally:
        await nats_consumer.stop_nats_consumer(app)


_LOGGER = "app.services.nats_consumer"
# Exception text a broker error could carry; no warning may repeat it.
_EXC_TEXT = "nats://herd-user:tok3n-value@broker:4222 replied with an error"


def _records(caplog):
    return [r for r in caplog.records if r.name == _LOGGER]


def _warnings(caplog):
    return [r.getMessage() for r in _records(caplog) if r.levelno == logging.WARNING]


class _FailingJetStream(_FakeJetStream):
    """A `_FakeJetStream` whose add_consumer (ensure_consumer) raises for one
    durable, or whose pull_subscribe raises for one subject, after a good
    connect (issue #1418)."""

    def __init__(self, *, fail_add_consumer_for=None, fail_subscribe_for=None, error=None):
        super().__init__()
        self._fail_add_consumer_for = fail_add_consumer_for
        self._fail_subscribe_for = fail_subscribe_for
        self._error = error if error is not None else RuntimeError(_EXC_TEXT)

    async def add_consumer(self, stream, config):
        if config.durable_name == self._fail_add_consumer_for:
            raise self._error
        await super().add_consumer(stream, config)

    async def pull_subscribe(self, subject_pattern, durable, config):
        if subject_pattern == self._fail_subscribe_for:
            raise self._error
        return await super().pull_subscribe(subject_pattern, durable, config)


def _setup_failure_line(durable, stream, not_running, running):
    return (
        f"NATS consumer setup failed for durable {durable} on stream {stream} "
        f"(RuntimeError); not running: {not_running}; still running: {running}. The "
        "connection is kept, and the setup of each consumer not running is retried in "
        "this process at intervals that start at 1s and double up to 60s, until it "
        "succeeds or the service stops; a later attempt that fails the same way is not "
        "logged again, but while the start keeps failing a reminder is logged at the "
        "first failed attempt 300s or more after the first failure or the last reminder; "
        "events published to their streams meanwhile wait there, kept up to each "
        "stream's max age, and are processed once these consumers start"
    )


async def _start_with(monkeypatch, caplog, js):
    conn = _FakeNatsConn(js)

    async def _connect(url, **kwargs):
        return conn

    _install_fake_nats(monkeypatch, _connect)
    monkeypatch.setattr(jetstream, "ensure_stream_exists", _fake_ensure_stream_exists)
    app = _FakeApp()
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await nats_consumer.start_nats_consumer(app)
    return app, conn


@pytest.mark.asyncio
async def test_reservations_setup_failure_is_not_called_a_connect_failure(monkeypatch, caplog):
    """Issue #1418: the connect succeeded and the reservations durable's setup
    raised. The warning names that durable and its stream, lists both durables
    as not running (the start stops at the first failure, so the health one is
    never reached), keeps the connection, and carries no exception text."""
    js = _FailingJetStream(fail_add_consumer_for=nats_consumer.NATS_DURABLE)

    app, conn = await _start_with(monkeypatch, caplog, js)

    assert _warnings(caplog) == [
        _setup_failure_line(
            nats_consumer.NATS_DURABLE,
            nats_consumer.NATS_STREAM,
            f"{nats_consumer.NATS_DURABLE}, {nats_consumer.HEALTH_DURABLE}",
            "none",
        )
    ]
    assert _records(caplog)[-1].exc_info is None
    assert "tok3n-value" not in caplog.text
    # No "consumers started" line: nothing started.
    assert [r.levelno for r in _records(caplog)] == [logging.WARNING]
    assert app.state.nats is conn
    # "The connection is kept": the failed setup neither closes nor drains it.
    assert conn.closed is False
    assert conn.drained is False
    assert not hasattr(app.state, "nats_consumer_task")
    assert not hasattr(app.state, "nats_health_consumer_task")
    assert js.subscribe_calls == []
    # The failed start left the background retry (issue #1350); stop it.
    await nats_consumer.stop_nats_consumer(app)


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["connect", "setup"])
async def test_a_cancelled_start_propagates_the_cancellation(monkeypatch, caplog, step):
    """Issue #1418 review: the start catches `Exception` only, so a
    CancelledError raised by the connect or by a setup step leaves
    start_nats_consumer instead of being logged as a failed start."""
    js = _FailingJetStream(
        fail_add_consumer_for=nats_consumer.NATS_DURABLE, error=asyncio.CancelledError()
    )
    conn = _FakeNatsConn(js)

    async def _connect(url, **kwargs):
        if step == "connect":
            raise asyncio.CancelledError()
        return conn

    _install_fake_nats(monkeypatch, _connect)
    monkeypatch.setattr(jetstream, "ensure_stream_exists", _fake_ensure_stream_exists)
    app = _FakeApp()
    with caplog.at_level(logging.WARNING, logger=_LOGGER), pytest.raises(asyncio.CancelledError):
        await nats_consumer.start_nats_consumer(app)

    assert _warnings(caplog) == []


@pytest.mark.asyncio
async def test_health_setup_failure_leaves_the_reservations_consumer_running(monkeypatch, caplog):
    """Issue #1418: the reservations subscription started and the health one's
    pull_subscribe raised. The reservations loop keeps running, and the warning
    says so: only the health durable is not running."""
    js = _FailingJetStream(fail_subscribe_for=nats_consumer.HEALTH_SUBJECT_PATTERN)

    app, conn = await _start_with(monkeypatch, caplog, js)
    try:
        assert _warnings(caplog) == [
            _setup_failure_line(
                nats_consumer.HEALTH_DURABLE,
                nats_consumer.HEALTH_STREAM,
                nats_consumer.HEALTH_DURABLE,
                nats_consumer.NATS_DURABLE,
            )
        ]
        assert "tok3n-value" not in caplog.text
        assert app.state.nats is conn
        assert conn.closed is False
        assert conn.drained is False
        task = app.state.nats_consumer_task
        assert isinstance(task, asyncio.Task)
        await asyncio.sleep(0.05)
        assert not task.done()
        assert not hasattr(app.state, "nats_health_consumer_task")
    finally:
        await nats_consumer.stop_nats_consumer(app)


@pytest.mark.asyncio
async def test_start_nats_consumer_swallows_connect_failure(monkeypatch):
    """A broker that is unreachable is logged; the app boots without consumers."""

    async def _connect(url, **kwargs):
        raise RuntimeError("connection refused")

    _install_fake_nats(monkeypatch, _connect)
    monkeypatch.setattr(jetstream, "ensure_stream_exists", _fake_ensure_stream_exists)

    app = _FakeApp()
    # Must not raise: notifications degrades to no event-driven delivery.
    await nats_consumer.start_nats_consumer(app)
    assert not hasattr(app.state, "nats_consumer_task")
    # The failed start left the background retry (issue #1350); stop it.
    await nats_consumer.stop_nats_consumer(app)


@pytest.mark.asyncio
async def test_stop_nats_consumer_is_noop_when_nothing_started():
    app = _FakeApp()
    # No tasks, no connection: stop must be a clean no-op.
    await nats_consumer.stop_nats_consumer(app)


@pytest.mark.asyncio
async def test_stop_nats_consumer_swallows_close_failure():
    app = _FakeApp()

    class _BadConn:
        async def close(self):
            raise RuntimeError("already closed")

    app.state.nats = _BadConn()
    # Close failure is logged, not raised.
    await nats_consumer.stop_nats_consumer(app)


@pytest.mark.asyncio
async def test_started_consumer_loop_heartbeats_a_slow_handler(monkeypatch):
    """Issue #911, wired end to end: a message fetched by the real consumer
    loop (the shared runtime's, issue #1350) whose handler outlasts several
    heartbeat intervals gets `in_progress` before it is acked. Fails if a loop
    is ever wired straight to `process_message` without the heartbeat."""
    msg = _FakeMsg(
        json.dumps({"event": "reservation.created", "user_id": str(uuid.uuid4())}).encode(),
        stream_seq=7,
    )
    msg.in_progress = AsyncMock()

    async def _slow_handler(event_data, session_factory, dedupe_key):
        await asyncio.sleep(0.1)

    sub = _FakeSubscription([msg])
    js = _FakeJetStream(subs_by_subject={nats_consumer.NATS_SUBJECT_PATTERN: sub})
    conn = _FakeNatsConn(js)

    async def _connect(url, **kwargs):
        return conn

    _install_fake_nats(monkeypatch, _connect)
    monkeypatch.setattr(jetstream, "ensure_stream_exists", _fake_ensure_stream_exists)
    monkeypatch.setattr(nats_consumer, "handle_event", _slow_handler)
    # The runtime heartbeats at half of the ack_wait it is handed: 0.01 s.
    monkeypatch.setattr(nats_consumer, "NATS_ACK_WAIT_SECONDS", 0.02)

    import app.database as app_db

    monkeypatch.setattr(app_db, "AsyncSessionLocal", _SessionLocal)

    app = _FakeApp()
    await nats_consumer.start_nats_consumer(app)
    try:
        for _ in range(100):
            await asyncio.sleep(0.01)
            if msg.ack.await_count:
                break
        msg.ack.assert_awaited_once()
        assert msg.in_progress.await_count >= 3
    finally:
        await nats_consumer.stop_nats_consumer(app)


@pytest.mark.asyncio
async def test_consumer_loop_passes_health_dlq_subject_for_health_subscription(monkeypatch):
    """The health subscription's loop hands process_message
    dlq_subject=HEALTH_DLQ_SUBJECT, not the reservations one, so a poison health
    message routes to herd.health.dlq.notifications (the mirror of integration's
    test of the same name)."""
    health_msg = _FakeMsg(b"not-json", stream_seq=3, stream=nats_consumer.HEALTH_STREAM)
    js = _FakeJetStream(
        subs_by_subject={nats_consumer.HEALTH_SUBJECT_PATTERN: _FakeSubscription([health_msg])}
    )
    conn = _FakeNatsConn(js)

    async def _connect(url, **kwargs):
        return conn

    _install_fake_nats(monkeypatch, _connect)
    monkeypatch.setattr(jetstream, "ensure_stream_exists", _fake_ensure_stream_exists)

    app = _FakeApp()
    await nats_consumer.start_nats_consumer(app)
    try:
        for _ in range(100):
            if health_msg.ack.await_count:
                break
            await asyncio.sleep(0.01)
    finally:
        await nats_consumer.stop_nats_consumer(app)

    assert js.published == [(nats_consumer.HEALTH_DLQ_SUBJECT, b"not-json")]
    health_msg.ack.assert_awaited_once()
    health_msg.nak.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [b"null", b"5", b"[1]", b'"text"', b"true"])
async def test_process_message_non_object_json_goes_to_dlq(body):
    """Issue #1074: valid JSON that is not an object is poison. Before the fix
    the handler's `.get` raised, the except branch's own `event_data.get`
    raised again, and the message escaped with no ack, nak, or DLQ copy."""
    msg = _FakeMsg(body)
    js = AsyncMock()

    async def _handler(event, sf, dedupe_key=None):
        raise AssertionError("handler should not be called on poison msg")

    result = await nats_consumer.process_message(msg, js, _handler, _session_factory)

    assert result == "dlq"
    js.publish.assert_awaited_once_with(nats_consumer.NATS_DLQ_SUBJECT, body)
    msg.ack.assert_awaited_once()
    msg.nak.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["none", "connect", "reservations-setup", "health-setup"])
async def test_start_nats_consumer_reports_whether_both_consumers_run(monkeypatch, failure):
    """Issue #1592: the start answers True only when both consumers run, and False
    after any failure it logged, a health setup failure that leaves the reservations
    consumer running included; the schema gate words its line from this answer."""
    js = {
        "none": _FakeJetStream(),
        "connect": _FakeJetStream(),
        "reservations-setup": _FailingJetStream(fail_add_consumer_for=nats_consumer.NATS_DURABLE),
        "health-setup": _FailingJetStream(fail_subscribe_for=nats_consumer.HEALTH_SUBJECT_PATTERN),
    }[failure]
    conn = _FakeNatsConn(js)

    async def _connect(url, **kwargs):
        if failure == "connect":
            raise RuntimeError(_EXC_TEXT)
        return conn

    _install_fake_nats(monkeypatch, _connect)
    monkeypatch.setattr(jetstream, "ensure_stream_exists", _fake_ensure_stream_exists)
    app = _FakeApp()
    try:
        started = await nats_consumer.start_nats_consumer(app)
    finally:
        await nats_consumer.stop_nats_consumer(app)

    assert started is (failure == "none")


@pytest.mark.asyncio
async def test_shutdown_after_a_deferred_start_that_raised_still_stops_the_consumer(monkeypatch):
    """OPS-SCHEMA-8, through the lifespan: the schema gate defers the consumer start,
    the start raises once the tables exist, and shutdown still runs
    stop_nats_consumer instead of ending at the gate's stop."""
    monkeypatch.setattr(
        main_module,
        "create_all_and_stamp",
        AsyncMock(
            return_value=SchemaInitOutcome(
                SchemaInitResult.ALREADY_MANAGED, frozenset({"a_new_table"})
            )
        ),
    )
    # `make migrate` has run by the first poll: the tables exist.
    monkeypatch.setattr(gate_module, "missing_model_tables", AsyncMock(return_value=set()))
    monkeypatch.setattr(
        main_module,
        "start_consumer_when_schema_ready",
        functools.partial(gate_module.start_consumer_when_schema_ready, poll_interval_seconds=0.01),
    )
    monkeypatch.setattr(
        main_module, "start_nats_consumer", AsyncMock(side_effect=RuntimeError("test start"))
    )
    stop = AsyncMock()
    monkeypatch.setattr(main_module, "stop_nats_consumer", stop)
    app = SimpleNamespace(state=SimpleNamespace())

    async with main_module.lifespan(app):
        gate_task = app.state.consumer_schema_gate_task
        await asyncio.wait_for(asyncio.wait([gate_task]), timeout=10)
        assert isinstance(gate_task.exception(), RuntimeError)

    stop.assert_awaited_once_with(app)


def test_the_durables_keep_their_server_side_names_and_settings():
    """Issue #1350: the move onto the shared runtime renames nothing the broker
    knows. A durable is found by its name and filter subject, so a renamed one
    would replay its stream or orphan its backlog on a live deployment; the
    dead-letter subjects are what operators inspect. The literals are the point."""
    assert nats_consumer.SUBSCRIPTIONS == (
        DurableSubscription(
            stream="HERD_RESERVATIONS",
            subject="herd.reservations.*",
            durable="notifications-consumer",
            dlq_subject="herd.reservations.dlq.notifications",
            task_attr="nats_consumer_task",
        ),
        DurableSubscription(
            stream="HERD_HEALTH",
            subject="herd.health.*",
            durable="notifications-health-consumer",
            dlq_subject="herd.health.dlq.notifications",
            task_attr="nats_health_consumer_task",
        ),
    )
    assert (nats_consumer.NATS_MAX_DELIVER, nats_consumer.NATS_FETCH_TIMEOUT_SECONDS) == (5, 5)


@pytest.mark.asyncio
async def test_start_hands_the_runtime_the_service_settings(monkeypatch):
    """start_nats_consumer hands the shared runtime this service's URL, durables,
    max_deliver, ack_wait, and fetch timeout, each read when it starts (the fetch
    timeout and ack_wait set to distinctive values here to show they are the
    module's constants, not literals)."""
    handed: dict = {}

    async def _runtime(app, **kwargs):
        handed.update(kwargs)
        return True

    monkeypatch.setattr(nats_consumer, "run_durable_consumer", _runtime)
    monkeypatch.setattr(nats_consumer, "NATS_FETCH_TIMEOUT_SECONDS", 0.37)
    monkeypatch.setattr(nats_consumer, "NATS_ACK_WAIT_SECONDS", 11)

    assert await nats_consumer.start_nats_consumer(SimpleNamespace(state=SimpleNamespace()))

    assert (
        handed["url"],
        handed["subscriptions"],
        handed["max_deliver"],
        handed["ack_wait"],
        handed["fetch_timeout"],
    ) == (
        nats_consumer.settings.nats_url,
        nats_consumer.SUBSCRIPTIONS,
        nats_consumer.NATS_MAX_DELIVER,
        11,
        0.37,
    )
