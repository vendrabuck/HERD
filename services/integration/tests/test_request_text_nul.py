"""Every request string the integration service takes is classified, and each one bound
for a text column refuses a NUL character (issue #1764, INTEG-HOOK-29).

PostgreSQL refuses a NUL in a text value (SQLSTATE 22021); SQLite stores one, so these
unit tests pin the refusal at the schema, and `test_request_text_nul_live_pg.py` ties it
to the database's own refusal. `CLASSIFICATION` is the space: the walk over the app's
routes (`herd_common.column_text.request_text_fields`) must find exactly these leaves,
and each leaf classified as bound for a text or jsonb column must carry the refusal.
"""

import uuid
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from app.database import Base, get_db
from app.main import app
from app.models.webhook import WebhookSubscription
from herd_common.column_text import (
    ENCRYPTED_OR_HASHED,
    FIXED_SET,
    FORWARDED_TEXT,
    classification_problems,
    column_coverage_problems,
    nul_text_refusal,
    request_text_fields,
    written_to,
)
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

SECRET = "3fcbb4bf16b0e162be24d2eb59065316c1e84194669ebf9270203280b18e18f7"

CLASSIFICATION = {
    "WebhookCreate.target_url": written_to(WebhookSubscription.target_url),
    "WebhookCreate.description": written_to(WebhookSubscription.description),
    "WebhookCreate.event_types[]": (FIXED_SET, "KNOWN_EVENT_TYPES"),
    "WebhookCreate.secret": (
        ENCRYPTED_OR_HASHED,
        "the signing key, stored encrypted by the secrets service (INTEG-HOOK-24)",
    ),
    "V1ReservationRequest.purpose": (
        FORWARDED_TEXT,
        "forwarded to reservations, which writes reservations.purpose",
    ),
    "V1ReservationRequest.purpose_category": (
        FIXED_SET,
        "forwarded to reservations, which holds it to the configured taxonomy",
    ),
}


# The `String(n)` columns no request string is written to, each with the reason
# (issue #1803). A delivery row is built from a NATS event and the delivery's result.
COLUMN_EXEMPTIONS = {
    "webhook_deliveries.event_id": "the NATS event's id",
    "webhook_deliveries.event_type": "the NATS event's name, one of the forwarded events",
    "webhook_deliveries.status": "a delivery status the service sets",
    "webhook_deliveries.last_error": (
        "a fixed refusal text, or delivery_error_text: an HTTP status or an exception class name"
    ),
}


def test_every_request_string_is_classified_and_column_bound_text_refuses_a_nul():
    assert classification_problems(request_text_fields(app), CLASSIFICATION) == []


def test_every_string_column_is_written_by_a_classified_leaf_or_exempt():
    assert column_coverage_problems(Base.metadata, CLASSIFICATION, COLUMN_EXEMPTIONS) == []


def _auth(role: str = "admin") -> dict:
    token = jwt.encode({"sub": str(uuid.uuid4()), "role": role}, SECRET, algorithm="HS256")
    return {"Authorization": f"Bearer {token}"}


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


@pytest.fixture
async def client(session_factory):
    async def _override_get_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()


NUL_TEXT = ["\x00", "a\x00", "\x00a"]


@pytest.mark.parametrize("text", NUL_TEXT)
@pytest.mark.parametrize(
    ("field", "body"),
    [
        ("target_url", lambda t: {"target_url": f"https://example.com/{t}"}),
        ("description", lambda t: {"target_url": "https://example.com/", "description": t}),
    ],
    ids=["target_url", "description"],
)
async def test_a_webhook_with_a_nul_is_a_422_that_stores_no_row_and_no_key(
    client, session_factory, fake_secrets, text, field, body
):
    resp = await client.post(
        "/webhooks", json={"event_types": ["reservation.created"], **body(text)}, headers=_auth()
    )
    assert (resp.status_code, resp.json()) == (422, nul_text_refusal("body", field))
    async with session_factory() as session:
        assert (await session.execute(select(WebhookSubscription))).scalars().all() == []
    # Refused before the route runs: no signing key was stored, so none is left.
    assert fake_secrets.calls == []
    assert fake_secrets.data == {}


async def test_a_webhook_with_tabs_and_newlines_in_its_description_is_registered(
    client, fake_secrets
):
    resp = await client.post(
        "/webhooks",
        json={
            "target_url": "https://example.com/hook",
            "event_types": ["reservation.created"],
            "description": "a\tb\nc",
        },
        headers=_auth(),
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["description"] == "a\tb\nc"


@pytest.mark.parametrize("text", NUL_TEXT)
async def test_a_v1_reservation_with_a_nul_purpose_is_a_422_before_any_forward(client, text):
    now = datetime.now(timezone.utc)
    resp = await client.post(
        "/reservations",
        json={
            "device_ids": [str(uuid.uuid4())],
            "start_time": now.isoformat(),
            "end_time": (now + timedelta(hours=2)).isoformat(),
            "purpose": text,
        },
        headers=_auth("user"),
    )
    assert (resp.status_code, resp.json()) == (422, nul_text_refusal("body", "purpose"))
