"""The activity consumer: settlement, subscription, and the connection it keeps apart
(issue #1944, RES-ACTIVITY-6).

Each message is settled through the real `process_durable_message` with a fake
message and a fake JetStream context: a malformed `device.activity` payload is
dead-lettered on its first delivery, a database error NAKs with the schedule's delay,
an unknown `event` is acked with nothing written, and a good one is written and acked.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from app.config import settings
from app.models.activity_ledger import DeviceActivityHour
from app.models.reservation import Reservation, ReservationStatus, TopologyType
from app.services import activity_consumer
from app.services.activity_consumer import (
    NATS_DLQ_SUBJECT,
    NATS_NAK_BACKOFF_SECONDS,
    SUBSCRIPTIONS,
    handle_event,
    process_message,
    start_activity_consumer,
    stop_activity_consumer,
)
from herd_common.activity import ACTIVITY_SUBJECT, build_activity_event
from herd_common.jetstream import DurableSubscription, nak_delay
from sqlalchemy import select

from tests._harness import TestSessionLocal

UTC = timezone.utc
AT = datetime(2026, 6, 1, 10, 15, tzinfo=UTC)
MARKER = "payload-marker-91e2"


class _Msg:
    def __init__(self, body: bytes, delivered: int = 1):
        self.data = body
        self.metadata = SimpleNamespace(num_delivered=delivered)
        self.ack = AsyncMock()
        self.nak = AsyncMock()


def _js() -> MagicMock:
    js = MagicMock()
    js.publish = AsyncMock()
    return js


async def _seed() -> tuple[uuid.UUID, uuid.UUID]:
    device, rid = uuid.uuid4(), uuid.uuid4()
    async with TestSessionLocal() as s:
        s.add(
            Reservation(
                id=rid,
                user_id=uuid.uuid4(),
                owner_name="o",
                device_ids=[device],
                topology_type=TopologyType.PHYSICAL,
                purpose="p",
                start_time=AT - timedelta(hours=1),
                end_time=AT + timedelta(hours=1),
                status=ReservationStatus.ACTIVE,
            )
        )
        await s.commit()
    return device, rid


def _payload(device: uuid.UUID, rid: uuid.UUID | None, **overrides) -> dict:
    body = build_activity_event(
        device_id=device, reservation_id=rid, kind="run_user", occurred_at=AT
    )
    return {**body, "event_id": str(uuid.uuid4()), **overrides}


async def _ledger() -> list:
    async with TestSessionLocal() as s:
        return list((await s.execute(select(DeviceActivityHour))).scalars().all())


# The subject inventory stages a committed config version's event on (inventory's
# `app.services.activity_events.CONFIG_VERSION_ACTIVITY_SUBJECT`, issue #1945); a
# literal here, since each service's package is `app`.
INVENTORY_ACTIVITY_SUBJECT = "herd.inventory.activity"


def test_the_subscriptions_are_pinned():
    """The broker knows each durable by these names: never renamed in place. One
    durable per producing stream (issues #1944 and #1945)."""
    assert SUBSCRIPTIONS == (
        DurableSubscription(
            stream="HERD_EXECUTION",
            subject="herd.execution.*",
            durable="reservations-execution-activity",
            dlq_subject="herd.execution.dlq.reservations",
            task_attr="activity_consumer_task",
        ),
        DurableSubscription(
            stream="HERD_INVENTORY",
            subject="herd.inventory.*",
            durable="reservations-inventory-activity",
            dlq_subject="herd.inventory.dlq.reservations",
            task_attr="inventory_activity_consumer_task",
        ),
    )
    # Each producer's subject is in its durable's filter; each DLQ subject (four tokens)
    # is not, and HERD_DLQ's `herd.*.dlq.>` keeps it.
    for sub, subject, producer in zip(
        SUBSCRIPTIONS,
        (ACTIVITY_SUBJECT, INVENTORY_ACTIVITY_SUBJECT),
        ("execution", "inventory"),
        strict=True,
    ):
        assert subject.split(".")[:2] == sub.subject.split(".")[:2] == ["herd", producer]
        assert len(subject.split(".")) == len(sub.subject.split(".")) == 3
        assert sub.dlq_subject.split(".")[:3] == ["herd", producer, "dlq"]
        assert len(sub.dlq_subject.split(".")) == 4
    assert len({sub.task_attr for sub in SUBSCRIPTIONS}) == len(SUBSCRIPTIONS)


def test_the_settings_are_the_shared_knobs():
    assert activity_consumer.NATS_ACK_WAIT_SECONDS == settings.nats_ack_wait_seconds
    assert NATS_NAK_BACKOFF_SECONDS == [
        int(n) for n in settings.nats_nak_backoff_seconds.split(",")
    ]


async def test_a_good_event_is_written_and_acked():
    device, rid = await _seed()
    msg = _Msg(json.dumps(_payload(device, rid)).encode())
    js = _js()
    assert await process_message(msg, js, TestSessionLocal) == "ack"
    msg.ack.assert_awaited_once()
    msg.nak.assert_not_awaited()
    js.publish.assert_not_awaited()
    (row,) = await _ledger()
    assert (row.reservation_id, row.device_id) == (rid, device)


async def test_a_config_version_event_counts_for_the_reservation_holding_the_device():
    """Inventory's event names no reservation: it is attributed by device and time
    (RES-ACTIVITY-3) to the reservation that holds the device then, and to no other."""
    device, rid = await _seed()
    await _seed()  # another reservation, on another device
    payload = _payload(device, None, kind="config_version")
    msg = _Msg(json.dumps(payload).encode())
    assert await process_message(msg, _js(), TestSessionLocal) == "ack"
    (row,) = await _ledger()
    assert (row.reservation_id, row.device_id) == (rid, device)


@pytest.mark.parametrize("index", [0, 1], ids=["execution", "inventory"])
async def test_each_durable_dead_letters_to_its_own_subject(monkeypatch, index):
    """The per-message callable the start hands the runtime settles a message with the
    DLQ subject of the durable it came from."""
    seen: dict = {}

    async def fake_runtime(host, **kwargs):
        seen.update(kwargs)
        return True

    monkeypatch.setattr(activity_consumer, "run_durable_consumer", fake_runtime)
    await start_activity_consumer(SimpleNamespace(state=SimpleNamespace(nats=None)))
    msg, js = _Msg(b"not json"), _js()
    await seen["process_message"](msg, js, SUBSCRIPTIONS[index])
    js.publish.assert_awaited_once_with(SUBSCRIPTIONS[index].dlq_subject, b"not json")
    msg.ack.assert_awaited_once()


async def test_an_event_attributed_to_nothing_is_acked_with_nothing_written():
    await _seed()
    msg = _Msg(json.dumps(_payload(uuid.uuid4(), None)).encode())
    assert await process_message(msg, _js(), TestSessionLocal) == "ack"
    assert await _ledger() == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"kind": MARKER},
        {"device_id": MARKER},
        {"occurred_at": "2026-06-01T10:15:00"},
        {"user_id": MARKER},
        {"config": MARKER},
    ],
    ids=["kind", "device", "naive-time", "user-id", "extra-key"],
)
async def test_a_malformed_activity_event_is_dead_lettered_on_its_first_delivery(overrides, caplog):
    device, rid = await _seed()
    body = json.dumps(_payload(device, rid, **overrides)).encode()
    msg = _Msg(body, delivered=1)
    js = _js()
    assert await process_message(msg, js, TestSessionLocal) == "dlq"
    js.publish.assert_awaited_once_with(NATS_DLQ_SUBJECT, body)
    msg.ack.assert_awaited_once()
    msg.nak.assert_not_awaited()
    assert await _ledger() == []
    # The logged refusal is the contract's fixed text, never the payload's value.
    assert MARKER not in caplog.text


@pytest.mark.parametrize("body", [b"not json", b"[1, 2]", b"null"], ids=["text", "list", "null"])
async def test_a_body_that_is_not_an_object_is_dead_lettered(body):
    msg = _Msg(body)
    js = _js()
    assert await process_message(msg, js, TestSessionLocal) == "dlq"
    js.publish.assert_awaited_once_with(NATS_DLQ_SUBJECT, body)
    msg.ack.assert_awaited_once()


@pytest.mark.parametrize("event", ["reservation.created", "device.health_changed", None, 7])
async def test_another_event_is_acked_with_nothing_written(event):
    device, rid = await _seed()
    payload = {"event": event, "device_id": str(device), "reservation_id": str(rid)}
    msg = _Msg(json.dumps(payload).encode())
    js = _js()
    assert await process_message(msg, js, TestSessionLocal) == "ack"
    msg.ack.assert_awaited_once()
    js.publish.assert_not_awaited()
    assert await _ledger() == []


class _DatabaseDown(Exception):
    pass


class _BrokenSession:
    async def __aenter__(self):
        session = MagicMock()
        session.execute = AsyncMock(side_effect=_DatabaseDown())
        return session

    async def __aexit__(self, *args):
        return False


@pytest.mark.parametrize("delivered", [1, 2, 4])
async def test_a_database_error_naks_with_the_schedules_delay(delivered):
    device, rid = await _seed()
    msg = _Msg(json.dumps(_payload(device, rid)).encode(), delivered=delivered)
    js = _js()
    assert await process_message(msg, js, _BrokenSession) == "nak"
    msg.nak.assert_awaited_once_with(delay=nak_delay(delivered, NATS_NAK_BACKOFF_SECONDS))
    msg.ack.assert_not_awaited()
    js.publish.assert_not_awaited()


async def test_a_database_error_at_the_last_delivery_is_dead_lettered():
    device, rid = await _seed()
    body = json.dumps(_payload(device, rid)).encode()
    msg = _Msg(body, delivered=activity_consumer.NATS_MAX_DELIVER)
    js = _js()
    assert await process_message(msg, js, _BrokenSession) == "dlq"
    js.publish.assert_awaited_once_with(NATS_DLQ_SUBJECT, body)


async def test_the_handler_commits_once_after_the_write():
    device, rid = await _seed()
    assert await handle_event(_payload(device, rid), TestSessionLocal) == [rid]
    assert await handle_event({"event": "other"}, TestSessionLocal) == []


# --- start and stop: a connection of its own ------------------------------------------


async def test_start_hands_the_runtime_a_host_apart_from_the_relays_connection(monkeypatch):
    relay_connection = object()
    app = SimpleNamespace(state=SimpleNamespace(nats=relay_connection))
    seen: dict = {}

    async def fake_runtime(host, **kwargs):
        seen["host"] = host
        seen["kwargs"] = kwargs
        host.state.nats = "consumer-connection"
        return True

    monkeypatch.setattr(activity_consumer, "run_durable_consumer", fake_runtime)
    assert await start_activity_consumer(app) is True
    assert seen["host"] is not app and seen["host"] is app.state.activity_consumer_host
    assert app.state.nats is relay_connection
    assert seen["kwargs"]["subscriptions"] == SUBSCRIPTIONS
    assert seen["kwargs"]["ack_wait"] == settings.nats_ack_wait_seconds
    assert seen["kwargs"]["max_deliver"] == activity_consumer.NATS_MAX_DELIVER

    stopped: dict = {}

    async def fake_stop(host, **kwargs):
        stopped["host"] = host
        stopped["subscriptions"] = kwargs["subscriptions"]

    monkeypatch.setattr(activity_consumer, "stop_durable_consumer", fake_stop)
    await stop_activity_consumer(app)
    assert stopped == {"host": seen["host"], "subscriptions": SUBSCRIPTIONS}
    assert app.state.nats is relay_connection


async def test_start_reports_a_start_left_to_the_retry(monkeypatch):
    app = SimpleNamespace(state=SimpleNamespace(nats=None))
    monkeypatch.setattr(activity_consumer, "run_durable_consumer", AsyncMock(return_value=False))
    assert await start_activity_consumer(app) is False


async def test_stop_without_a_start_does_nothing(monkeypatch):
    stop = AsyncMock()
    monkeypatch.setattr(activity_consumer, "stop_durable_consumer", stop)
    await stop_activity_consumer(SimpleNamespace(state=SimpleNamespace()))
    stop.assert_not_awaited()


# --- the two settings (RES-CONFIG-1, RES-ACTIVITY-6) ---------------------------------


@pytest.mark.parametrize("value", ["", "1,,2", "1,-5", "a,b", " "])
def test_a_malformed_nak_schedule_stops_settings_from_loading(monkeypatch, value):
    from app.config import Settings
    from pydantic import ValidationError

    monkeypatch.setenv("NATS_NAK_BACKOFF_SECONDS", value)
    with pytest.raises(ValidationError) as excinfo:
        Settings(_env_file=None)
    assert [e["loc"] for e in excinfo.value.errors()] == [("nats_nak_backoff_seconds",)]


def test_a_nak_schedule_is_normalized(monkeypatch):
    from app.config import Settings

    monkeypatch.setenv("NATS_NAK_BACKOFF_SECONDS", " 2, 4 ,8")
    assert Settings(_env_file=None).nats_nak_backoff_seconds == "2,4,8"


@pytest.mark.parametrize("value", ["1", "0", "-73311"])
def test_an_ack_wait_below_two_refuses_without_the_value(monkeypatch, value):
    from app.config import Settings
    from pydantic import ValidationError

    monkeypatch.setenv("NATS_ACK_WAIT_SECONDS", value)
    with pytest.raises(ValidationError) as excinfo:
        Settings(_env_file=None)
    (error,) = excinfo.value.errors()
    assert error["loc"] == ("nats_ack_wait_seconds",)
    assert error["msg"] == "Value error, NATS_ACK_WAIT_SECONDS must be at least 2 seconds"
    if value == "-73311":
        assert value not in str(excinfo.value)
