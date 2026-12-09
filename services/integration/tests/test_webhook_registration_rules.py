"""Webhook registration and ledger-read rules pinned at their edges.

- INTEG-HOOK-2 and INTEG-HOOK-5: `target_url` and `secret` are refused one past
  their length bounds with the exact validation item, and accepted on the bound,
  through the real route; a refused body stores no row and no key.
- INTEG-HOOK-5: a generated key is `secrets.token_urlsafe(32)`, 32 random bytes as
  43 URL-safe characters, a new one for every registration, and the one stored.
- INTEG-HOOK-24: when the row cannot be written, the read that decides whether to
  remove the stored key looks for THIS subscription only: other subscriptions
  already in the table (any number of them) never make it keep the key; and a
  cleanup that itself fails is not swallowed.
- INTEG-HOOK-10: the delivery history answers 100 rows when no `limit` is given and
  never more than 500.

The database is a file-backed SQLite database per test; the secrets service is the
conftest's in-memory fake.
"""

from __future__ import annotations

import re
import uuid

import jwt
import pytest
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.webhook import WebhookDelivery, WebhookSubscription
from app.routers import webhooks as webhooks_mod
from app.schemas.webhook import WebhookCreate
from app.services import signing_keys
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool


@pytest.fixture
async def session_factory(tmp_path):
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


def _headers() -> dict:
    token = jwt.encode(
        {"sub": str(uuid.uuid4()), "role": "admin"}, settings.secret_key, algorithm="HS256"
    )
    return {"Authorization": f"Bearer {token}"}


def _client(session_factory) -> AsyncClient:
    async def _override_get_db():
        async with session_factory() as s:
            yield s

    app.dependency_overrides[get_db] = _override_get_db
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def _body(**extra) -> dict:
    return {
        "target_url": "https://recv.example/hook",
        "event_types": ["reservation.created"],
    } | extra


async def _subscription_ids(session_factory) -> list[uuid.UUID]:
    async with session_factory() as s:
        return list((await s.execute(select(WebhookSubscription.id))).scalars().all())


# --- field bounds (INTEG-HOOK-2, INTEG-HOOK-5) ------------------------------------


@pytest.mark.parametrize(
    "extra,item",
    [
        (
            {"target_url": ""},
            {
                "type": "string_too_short",
                "loc": ["body", "target_url"],
                "msg": "String should have at least 1 character",
            },
        ),
        (
            {"target_url": "h"},
            {
                "type": "value_error",
                "loc": ["body", "target_url"],
                "msg": "Value error, target_url must be an http or https URL",
            },
        ),
        (
            {"secret": "s" * 513},
            {
                "type": "string_too_long",
                "loc": ["body", "secret"],
                "msg": "String should have at most 512 characters",
            },
        ),
    ],
    ids=["empty-url", "one-character-url", "513-character-secret"],
)
async def test_a_registration_past_a_bound_is_the_exact_item_and_stores_nothing(
    session_factory, fake_secrets, extra, item
):
    """An empty URL is refused by its length (the URL rule never runs on it); a
    one-character URL passes the length and is refused by the scheme rule; a secret
    of 513 characters by its length."""
    async with _client(session_factory) as c:
        resp = await c.post("/webhooks", json=_body(**extra), headers=_headers())

    assert (resp.status_code, resp.json()) == (422, {"detail": [item]})
    assert await _subscription_ids(session_factory) == []
    assert fake_secrets.calls == []


async def test_a_512_character_secret_is_the_key_stored_and_answered(session_factory, fake_secrets):
    secret = "s" * 511 + "e"
    async with _client(session_factory) as c:
        resp = await c.post("/webhooks", json=_body(secret=secret), headers=_headers())

    assert resp.status_code == 201, resp.text
    assert resp.json()["secret"] == secret
    assert [data["hmac_key"] for data in fake_secrets.data.values()] == [secret]


async def test_a_generated_key_is_32_random_bytes_new_for_every_registration_and_stored(
    session_factory, fake_secrets
):
    """`secrets.token_urlsafe(32)`: 32 random bytes, base64url without padding, is
    43 characters of the URL-safe alphabet."""
    async with _client(session_factory) as c:
        answers = [
            (await c.post("/webhooks", json=_body(), headers=_headers())).json() for _ in range(3)
        ]

    keys = [answer["secret"] for answer in answers]
    assert all(re.fullmatch(r"[A-Za-z0-9_-]{43}", key) for key in keys), keys
    assert len(set(keys)) == 3
    assert sorted(data["hmac_key"] for data in fake_secrets.data.values()) == sorted(keys)


# --- the cleanup of a row that was not written (INTEG-HOOK-24) ---------------------


async def _seed_subscriptions(session_factory, fake, count: int) -> dict[uuid.UUID, uuid.UUID]:
    """`count` subscriptions already registered, each with its key: {row id: key id}."""
    seeded = {}
    async with session_factory() as s:
        for _ in range(count):
            subscription_id = uuid.uuid4()
            key_id = fake.put(f"key-of-{subscription_id}", subscription_id)
            s.add(
                WebhookSubscription(
                    id=subscription_id,
                    target_url="https://other.example/hook",
                    event_types=["reservation.created"],
                    signing_key_id=key_id,
                )
            )
            seeded[subscription_id] = key_id
        await s.commit()
    return seeded


def _commit_fails(session) -> None:
    """The next commit of `session` raises before anything reaches the database, as
    a connection lost between the key store and the row insert would."""

    async def _lost():
        raise RuntimeError("database went away")

    session.commit = _lost


@pytest.mark.parametrize("others", [1, 3])
async def test_a_row_not_written_removes_its_key_whatever_other_rows_exist(
    session_factory, fake_secrets, others
):
    """Through the route function on a real session: the read after the failed
    commit finds no row with THIS id, so the key is removed, although other
    subscriptions are in the table; theirs are untouched."""
    seeded = await _seed_subscriptions(session_factory, fake_secrets, others)
    body = WebhookCreate(**_body(secret="new-key"))
    async with session_factory() as db:
        _commit_fails(db)
        with pytest.raises(RuntimeError, match="database went away"):
            await webhooks_mod.create_webhook(body, {"sub": str(uuid.uuid4()), "role": "admin"}, db)

    assert sorted(fake_secrets.data) == sorted(seeded.values())
    assert sorted(await _subscription_ids(session_factory)) == sorted(seeded)
    assert [method for method, _, _ in fake_secrets.calls] == ["POST", "DELETE"]


@pytest.mark.parametrize("others", [1, 3])
async def test_a_row_not_written_through_the_route_removes_its_key_and_answers_500(
    session_factory, fake_secrets, others
):
    seeded = await _seed_subscriptions(session_factory, fake_secrets, others)

    async def _override_get_db():
        async with session_factory() as s:
            _commit_fails(s)
            yield s

    app.dependency_overrides[get_db] = _override_get_db
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        resp = await c.post("/webhooks", json=_body(secret="new-key"), headers=_headers())

    assert resp.status_code == 500
    assert sorted(fake_secrets.data) == sorted(seeded.values())
    assert sorted(await _subscription_ids(session_factory)) == sorted(seeded)


async def test_a_cleanup_that_itself_fails_is_raised_not_swallowed(
    session_factory, fake_secrets, monkeypatch
):
    """The removal of the stored key raises something the cleanup does not expect:
    that error reaches the caller (the commit's error is its context), so a failed
    cleanup is never dropped silently."""
    real_call = signing_keys.call_service

    async def _broken_delete(base_url, method, path, **kwargs):
        if method == "DELETE":
            raise LookupError("the secrets client broke")
        return await real_call(base_url, method, path, **kwargs)

    monkeypatch.setattr(signing_keys, "call_service", _broken_delete)
    body = WebhookCreate(**_body(secret="new-key"))
    async with session_factory() as db:
        _commit_fails(db)
        with pytest.raises(LookupError, match="the secrets client broke") as raised:
            await webhooks_mod.create_webhook(body, {"sub": str(uuid.uuid4()), "role": "admin"}, db)

    assert isinstance(raised.value.__context__, RuntimeError)
    assert str(raised.value.__context__) == "database went away"


# --- the delivery history's size (INTEG-HOOK-10) ------------------------------------


@pytest.fixture
async def subscription_with_501_rows(session_factory) -> uuid.UUID:
    """One subscription with 501 ledger rows, and a second one with rows of its own
    that no answer about the first may count."""
    async with session_factory() as s:
        mine = WebhookSubscription(target_url="https://a.example/h", event_types=["x"])
        other = WebhookSubscription(target_url="https://b.example/h", event_types=["x"])
        s.add_all([mine, other])
        await s.flush()
        for owner, count in ((mine, 501), (other, 3)):
            s.add_all(
                WebhookDelivery(
                    subscription_id=owner.id,
                    event_id=f"evt-{i}",
                    event_type="reservation.created",
                    status="delivered",
                    attempts=1,
                )
                for i in range(count)
            )
        await s.commit()
        return mine.id


@pytest.mark.parametrize(
    "query,count",
    [("", 100), ("?limit=1", 1), ("?limit=499", 499), ("?limit=500", 500), ("?limit=501", 500)],
    ids=["default", "one", "499", "500", "501"],
)
async def test_the_delivery_history_answers_100_by_default_and_at_most_500(
    session_factory, subscription_with_501_rows, query, count
):
    async with _client(session_factory) as c:
        resp = await c.get(
            f"/webhooks/{subscription_with_501_rows}/deliveries{query}", headers=_headers()
        )

    assert resp.status_code == 200, resp.text
    rows = resp.json()
    assert len(rows) == count
    assert {row["subscription_id"] for row in rows} == {str(subscription_with_501_rows)}
