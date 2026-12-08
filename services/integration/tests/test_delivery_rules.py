"""Delivery rules pinned at their edges (INTEG-HOOK-13, INTEG-HOOK-17, INTEG-HOOK-21).

- INTEG-HOOK-17: the "already delivered" check is per (subscription, event): a
  `delivered` row of the same subscription for ANOTHER event, or of another
  subscription for the SAME event, never makes a delivery skip, whether one or
  several such rows are in the ledger; it is driven through `deliver_one` and
  through the consumer's `handle_event`.
- INTEG-HOOK-13: the waits between attempts start at 0.5 seconds and double up to
  a 5 second cap; each attempt is cut at the delivery timeout (a real receiver on
  127.0.0.1 that answers late); and with nothing configured an event is attempted
  `WEBHOOK_DELIVERY_ATTEMPTS` = 4 times.
- A delivery target cannot be changed once loaded.

The database is a file-backed SQLite database per test; the secrets service is the
conftest's in-memory fake.
"""

from __future__ import annotations

import asyncio
import dataclasses
import types
import uuid

import httpx
import pytest
from app.config import settings
from app.database import Base
from app.models.webhook import WebhookDelivery, WebhookSubscription
from app.services import delivery as delivery_mod
from app.services import nats_consumer
from app.services.delivery import Target, deliver_one
from herd_common import retry as retry_mod
from sqlalchemy import null as sa_null
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

EVENT = "reservation.created"
BODY = b'{"event": "reservation.created", "event_id": "evt-new"}'


@pytest.fixture
async def session_factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/t.db", poolclass=NullPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


@pytest.fixture
def waits(monkeypatch) -> list[float]:
    """The waits between attempts, recorded instead of slept."""
    recorded: list[float] = []

    async def _sleep(seconds):
        recorded.append(seconds)

    monkeypatch.setattr(retry_mod, "asyncio", types.SimpleNamespace(sleep=_sleep))
    return recorded


def _receiver(monkeypatch, status_code: int) -> list[str]:
    """Every POST is answered `status_code`; returns the URLs posted to."""
    posted: list[str] = []

    def _answer(request: httpx.Request) -> httpx.Response:
        posted.append(str(request.url))
        return httpx.Response(status_code)

    real_client = httpx.AsyncClient

    def _client(**kwargs):
        return real_client(transport=httpx.MockTransport(_answer), **kwargs)

    monkeypatch.setattr(delivery_mod.httpx, "AsyncClient", _client)
    return posted


async def _subscription(session_factory, fake, url="https://recv.example/hook") -> Target:
    subscription_id = uuid.uuid4()
    key_id = fake.put(f"key-{subscription_id}", subscription_id)
    async with session_factory() as s:
        s.add(
            WebhookSubscription(
                id=subscription_id, target_url=url, event_types=[EVENT], signing_key_id=key_id
            )
        )
        await s.commit()
    return Target(id=subscription_id, target_url=url, signing_key_id=key_id)


async def _seed_delivered(session_factory, rows: list[tuple[uuid.UUID, str]]) -> None:
    async with session_factory() as s:
        s.add_all(
            WebhookDelivery(
                subscription_id=subscription_id,
                event_id=event_id,
                event_type=EVENT,
                status="delivered",
                attempts=1,
                response_status=200,
            )
            for subscription_id, event_id in rows
        )
        await s.commit()


async def _ledger(session_factory) -> set[tuple[uuid.UUID, str, str]]:
    async with session_factory() as s:
        rows = (await s.execute(select(WebhookDelivery))).scalars().all()
    return {(r.subscription_id, r.event_id, r.status) for r in rows}


# --- the dedupe check is per (subscription, event) (INTEG-HOOK-17) --------------


@pytest.mark.parametrize("others", [1, 2], ids=["one-other-row", "two-other-rows"])
@pytest.mark.parametrize("path", ["deliver_one", "handle_event"])
async def test_a_delivered_row_of_another_event_or_subscription_never_skips_a_delivery(
    session_factory, fake_secrets, monkeypatch, others, path
):
    posted = _receiver(monkeypatch, 200)
    target = await _subscription(session_factory, fake_secrets)
    neighbour = await _subscription(session_factory, fake_secrets, "https://other.example/hook")
    # The same subscription, delivered for other events; and the neighbour,
    # delivered for this very event (it is delivered for it again only through
    # handle_event, where it is skipped).
    seeded = [(target.id, f"evt-old-{i}") for i in range(others)] + [(neighbour.id, "evt-new")]
    await _seed_delivered(session_factory, seeded)

    if path == "deliver_one":
        result = await deliver_one(
            session_factory, target, BODY, "evt-new", EVENT, timeout=1.0, attempts=1
        )
        assert result == "delivered"
    else:
        await nats_consumer.handle_event({"event": EVENT}, BODY, session_factory, "evt-new")

    assert posted == [target.target_url]
    assert await _ledger(session_factory) == {
        *((sid, eid, "delivered") for sid, eid in seeded),
        (target.id, "evt-new", "delivered"),
    }


# --- the attempts and the waits between them (INTEG-HOOK-13) ---------------------


async def test_the_waits_between_attempts_double_from_half_a_second_to_a_5_second_cap(
    session_factory, fake_secrets, monkeypatch, waits
):
    posted = _receiver(monkeypatch, 503)
    target = await _subscription(session_factory, fake_secrets)

    result = await deliver_one(
        session_factory, target, BODY, "evt-new", EVENT, timeout=1.0, attempts=7
    )

    assert result == "dead"
    assert len(posted) == 7
    assert waits == [0.5, 1.0, 2.0, 4.0, 5.0, 5.0]


async def test_with_nothing_configured_an_event_is_attempted_4_times(
    session_factory, fake_secrets, monkeypatch, waits
):
    """WEBHOOK_DELIVERY_ATTEMPTS defaults to 4 (docs/ENV_VARS.md); the consumer reads
    it from settings. The unit run sets no such variable, so this is the default."""
    posted = _receiver(monkeypatch, 500)
    target = await _subscription(session_factory, fake_secrets)

    await nats_consumer.handle_event({"event": EVENT}, BODY, session_factory, "evt-new")

    assert len(posted) == 4
    async with session_factory() as s:
        [row] = (await s.execute(select(WebhookDelivery))).scalars().all()
    assert (row.subscription_id, row.status, row.attempts) == (target.id, "dead", 4)


async def _late_receiver(delay: float):
    """A receiver on 127.0.0.1 that answers 200 `delay` seconds after a request."""

    async def _handle(reader, writer):
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            length = 0
            for line in head.decode("latin-1").split("\r\n"):
                if line.lower().startswith("content-length:"):
                    length = int(line.split(":", 1)[1])
            await reader.readexactly(length)
            await asyncio.sleep(delay)
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    return await asyncio.start_server(_handle, "127.0.0.1", 0)


@pytest.mark.parametrize("timeout,outcome", [(0.2, "dead"), (5.0, "delivered")])
async def test_each_attempt_is_cut_at_the_delivery_timeout(
    session_factory, fake_secrets, monkeypatch, timeout, outcome
):
    """A receiver that answers after one second: a 0.2 second timeout records the
    attempt as a read timeout, a 5 second one gets the answer."""
    monkeypatch.setattr(settings, "webhook_allowed_hosts", "127.0.0.1/32")
    server = await _late_receiver(1.0)
    port = server.sockets[0].getsockname()[1]
    try:
        target = await _subscription(session_factory, fake_secrets, f"http://127.0.0.1:{port}/h")
        result = await deliver_one(
            session_factory, target, BODY, "evt-new", EVENT, timeout=timeout, attempts=1
        )
    finally:
        server.close()
        await server.wait_closed()

    assert result == outcome
    async with session_factory() as s:
        [row] = (await s.execute(select(WebhookDelivery))).scalars().all()
    if outcome == "dead":
        assert (row.last_error, row.response_status) == ("delivery failed (ReadTimeout)", None)
    else:
        assert (row.last_error, row.response_status) == (None, 200)


# --- a target is fixed once loaded ----------------------------------------------


def test_a_delivery_target_cannot_be_changed_once_loaded():
    """The fan-out shares each loaded target between concurrent deliveries; none of
    them can point it at another URL or key."""
    target = Target(id=uuid.uuid4(), target_url="https://a.example/h", signing_key_id=uuid.uuid4())
    for field, value in (("target_url", "https://b.example/h"), ("signing_key_id", None)):
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(target, field, value)
    assert target.target_url == "https://a.example/h"


# --- the ledger row's required columns --------------------------------------------


@pytest.mark.parametrize(
    "column",
    ["subscription_id", "event_id", "event_type", "status", "attempts", "created_at"],
)
async def test_the_ledger_refuses_a_row_missing_a_required_column(session_factory, column):
    """A ledger row is keyed by (subscription, event) and read by its status and
    attempt count (INTEG-HOOK-14, INTEG-HOOK-17): the table refuses a row without
    any of them, and accepts the same row with every one set."""
    async with session_factory() as s:
        sub = WebhookSubscription(target_url="https://a.example/h", event_types=[EVENT])
        s.add(sub)
        await s.commit()
        subscription_id = sub.id

    def _row(**override):
        values = {
            "subscription_id": subscription_id,
            "event_id": "evt-1",
            "event_type": EVENT,
            "status": "dead",
            "attempts": 2,
        } | override
        return WebhookDelivery(**values)

    async with session_factory() as s:
        broken = _row()
        setattr(broken, column, sa_null())
        s.add(broken)
        with pytest.raises(IntegrityError, match="NOT NULL"):
            await s.commit()

    async with session_factory() as s:
        s.add(_row())
        await s.commit()
    assert await _ledger(session_factory) == {(subscription_id, "evt-1", "dead")}
