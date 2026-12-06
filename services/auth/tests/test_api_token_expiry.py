"""The expiry a token is created with (IAM-APITOK-5, issue #1735).

The create refuses an `expires_at` the exchange would already refuse, judged by the
same comparison (`expiry_has_passed`: at or before now, no tzinfo read as UTC) on the
service's own clock, so a token can no longer be created expired. Every request form
of one instant gets the same answer, and the row holds the UTC instant.

The clocks are fixed through the two `_utcnow` seams, so the boundary is exact.
"""

import os
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from app.models.api_token import ApiToken, expiry_has_passed
from app.models.user import Role, User
from app.schemas import api_token as api_token_schema
from app.schemas.api_token import CreateApiTokenRequest
from app.services import api_token_service
from app.services.api_token_service import create_api_token, exchange_api_token
from herd_common.timeutil import to_utc_instant
from pydantic import ValidationError
from sqlalchemy import select

from tests._harness import TestSessionLocal, mock_user

NOW = datetime(2031, 3, 4, 5, 6, 7, 500000, tzinfo=timezone.utc)

NOT_FUTURE = "expires_at must be in the future"
NO_UTC_EQUIVALENT = (
    "expires_at must fall between 0001-01-01T00:00:00Z and 9999-12-31T23:59:59.999999Z "
    "once converted to UTC"
)

# Distances from NOW on both sides of the boundary, and the boundary itself.
STEP_NAMES = {
    timedelta(days=-1): "a day before",
    timedelta(seconds=-1): "a second before",
    timedelta(microseconds=-1): "a microsecond before",
    timedelta(0): "exactly now",
    timedelta(microseconds=1): "a microsecond after",
    timedelta(seconds=1): "a second after",
    timedelta(days=365 * 50): "fifty years after",
}
STEPS = list(STEP_NAMES)


def _forms(instant: datetime) -> list[tuple[str, str]]:
    """One instant written the ways a client can write it."""
    return [
        ("utc Z", instant.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")),
        ("utc offset", instant.astimezone(timezone.utc).isoformat()),
        ("no offset", instant.astimezone(timezone.utc).replace(tzinfo=None).isoformat()),
        ("ahead of utc", instant.astimezone(timezone(timedelta(hours=5, minutes=30))).isoformat()),
        ("behind utc", instant.astimezone(timezone(timedelta(hours=-8))).isoformat()),
    ]


CASES = [
    pytest.param(step, form, text, id=f"{STEP_NAMES[step]}, {form}")
    for step in STEPS
    for form, text in _forms(NOW + step)
]


@pytest.fixture
def fixed_clock(monkeypatch):
    monkeypatch.setattr(api_token_schema, "_utcnow", lambda: NOW)
    monkeypatch.setattr(api_token_service, "_utcnow", lambda: NOW)


def _body(**extra) -> dict:
    return {"name": "bot", "principal_id": str(uuid.uuid4()), "role": "user", **extra}


async def _make_principal(username: str) -> User:
    user = User(
        id=uuid.uuid4(),
        email=f"{username}@test.com",
        username=username,
        hashed_password="fake",
        is_active=True,
        role=Role.USER,
    )
    async with TestSessionLocal() as session:
        session.add(user)
        await session.commit()
        await session.refresh(user)
    return user


async def _rows() -> list[ApiToken]:
    async with TestSessionLocal() as session:
        return list((await session.execute(select(ApiToken))).scalars().all())


def _as_utc(value: str | datetime) -> datetime:
    parsed = datetime.fromisoformat(value) if isinstance(value, str) else value
    return to_utc_instant(parsed)


# --- The schema (unit) ---


@pytest.mark.parametrize(("step", "form", "text"), CASES)
def test_an_expiry_at_or_before_now_is_refused_and_one_after_is_taken_as_its_utc_instant(
    fixed_clock, step, form, text
):
    if step <= timedelta(0):
        with pytest.raises(ValidationError) as exc:
            CreateApiTokenRequest.model_validate(_body(expires_at=text))
        errors = exc.value.errors()
        assert [(e["type"], e["loc"], e["msg"]) for e in errors] == [
            ("value_error", ("expires_at",), NOT_FUTURE)
        ]
    else:
        body = CreateApiTokenRequest.model_validate(_body(expires_at=text))
        assert body.expires_at == NOW + step
        assert body.expires_at.utcoffset() == timedelta(0)


def test_no_expiry_is_accepted_absent_or_null(fixed_clock):
    assert CreateApiTokenRequest.model_validate(_body()).expires_at is None
    assert CreateApiTokenRequest.model_validate(_body(expires_at=None)).expires_at is None


@pytest.mark.parametrize(
    "text",
    ["9999-12-31T23:59:59-00:01", "9999-12-31T23:00:00-05:00", "0001-01-01T00:00:00+05:00"],
)
def test_an_expiry_with_no_utc_equivalent_is_a_field_error(fixed_clock, text):
    with pytest.raises(ValidationError) as exc:
        CreateApiTokenRequest.model_validate(_body(expires_at=text))
    assert [(e["type"], e["loc"], e["msg"]) for e in exc.value.errors()] == [
        ("value_error", ("expires_at",), NO_UTC_EQUIVALENT)
    ]


@pytest.mark.parametrize(
    "text", ["9999-12-31T23:59:59.999999Z", "9999-12-31T23:59:59.999999", "10000-01-01T00:00:00Z"]
)
def test_the_last_utc_instant_is_accepted_and_nothing_past_it_parses(fixed_clock, text):
    if text.startswith("10000"):
        # Not a datetime at all: pydantic's own parse error, before this rule.
        with pytest.raises(ValidationError) as exc:
            CreateApiTokenRequest.model_validate(_body(expires_at=text))
        assert [e["loc"] for e in exc.value.errors()] == [("expires_at",)]
        assert NO_UTC_EQUIVALENT not in str(exc.value)
    else:
        body = CreateApiTokenRequest.model_validate(_body(expires_at=text))
        assert body.expires_at == datetime.max.replace(tzinfo=timezone.utc)


async def _create_and_exchange_verdicts(username: str) -> list[tuple]:
    """For every step and written form: does the create accept it, and does the exchange
    accept a token expiring at that instant? The exchange's row is written through the
    service, which does not judge the expiry, so a value the create refuses is tried too."""
    principal = await _make_principal(username)
    verdicts = []
    for step in STEPS:
        for form, text in _forms(NOW + step):
            try:
                CreateApiTokenRequest.model_validate(_body(expires_at=text))
                create_accepts = True
            except ValidationError:
                create_accepts = False
            async with TestSessionLocal() as session:
                _, raw = await create_api_token(
                    session,
                    name="bot",
                    principal=principal,
                    role=Role.USER,
                    expires_at=_as_utc(text),
                    created_by=None,
                )
            async with TestSessionLocal() as session:
                exchange_accepts = await exchange_api_token(session, raw) is not None
            verdicts.append((step, form, create_accepts, exchange_accepts))
    return verdicts


async def test_the_create_accepts_exactly_the_expiries_the_exchange_accepts(fixed_clock):
    """At one instant, a value the create refuses is one the exchange refuses, and a value
    the create accepts is one the exchange accepts."""
    verdicts = await _create_and_exchange_verdicts("parity")
    assert [v for v in verdicts if v[2] != v[3]] == []
    # The space holds both answers, so the agreement is not vacuous.
    assert {v[2] for v in verdicts} == {True, False}


# --- A value with no offset is UTC, whatever the process's zone ---
#
# Under TZ=UTC (CI, this host) reading a naive value as UTC and reading it in the local
# zone give the same instant, so only a process in another zone can tell them apart.


@pytest.fixture(params=["XET-5:30", "XWT8"], ids=["east of utc", "west of utc"])
def host_zone(request):
    """Run with the process's local zone fixed east (+05:30) or west (-08:00) of UTC
    (POSIX TZ strings, no zone files), restoring the zone after."""
    saved = os.environ.get("TZ")
    os.environ["TZ"] = request.param
    time.tzset()
    try:
        # The fixture took effect: a naive value read in the local zone is not UTC.
        local = datetime(2031, 1, 1).astimezone(timezone.utc)
        assert local != datetime(2031, 1, 1, tzinfo=timezone.utc)
        yield
    finally:
        if saved is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = saved
        time.tzset()


def test_the_create_judges_a_value_with_no_offset_as_utc_whatever_the_host_zone(
    host_zone, fixed_clock
):
    naive_now = NOW.replace(tzinfo=None)
    after = (naive_now + timedelta(microseconds=1)).isoformat()
    body = CreateApiTokenRequest.model_validate(_body(expires_at=after))
    assert body.expires_at == NOW + timedelta(microseconds=1)
    for refused in (naive_now, naive_now - timedelta(microseconds=1)):
        with pytest.raises(ValidationError) as exc:
            CreateApiTokenRequest.model_validate(_body(expires_at=refused.isoformat()))
        assert [(e["loc"], e["msg"]) for e in exc.value.errors()] == [(("expires_at",), NOT_FUTURE)]


def test_expiry_has_passed_reads_a_value_with_no_offset_as_utc_whatever_the_host_zone(
    host_zone,
):
    naive_now = NOW.replace(tzinfo=None)
    assert expiry_has_passed(naive_now - timedelta(microseconds=1), NOW) is True
    assert expiry_has_passed(naive_now, NOW) is True
    assert expiry_has_passed(naive_now + timedelta(microseconds=1), NOW) is False


async def test_the_create_and_the_exchange_agree_whatever_the_host_zone(host_zone, fixed_clock):
    verdicts = await _create_and_exchange_verdicts("parity-zone")
    assert [v for v in verdicts if v[2] != v[3]] == []
    assert {v[2] for v in verdicts} == {True, False}


# --- The route (functional) ---


@pytest.fixture
async def admin_client(make_client):
    async with make_client(mock_user(Role.ADMIN, username="expiryadmin")) as ac:
        yield ac


@pytest.mark.parametrize("step", [timedelta(seconds=-1), timedelta(0)], ids=["before", "at"])
async def test_post_with_an_expiry_at_or_before_now_is_422_and_writes_nothing(
    fixed_clock, admin_client, step
):
    principal = await _make_principal("refused")
    resp = await admin_client.post(
        "/tokens",
        json={
            "name": "dead",
            "principal_id": str(principal.id),
            "role": "user",
            "expires_at": (NOW + step).isoformat(),
        },
    )
    assert resp.status_code == 422
    assert [(e["loc"], e["msg"]) for e in resp.json()["detail"]] == [
        (["body", "expires_at"], NOT_FUTURE)
    ]
    assert await _rows() == []
    listed = await admin_client.get("/tokens")
    assert listed.status_code == 200
    assert listed.json() == []


async def test_post_with_an_expiry_one_second_after_now_is_201_and_exchanges(
    fixed_clock, admin_client
):
    principal = await _make_principal("accepted")
    resp = await admin_client.post(
        "/tokens",
        json={
            "name": "live",
            "principal_id": str(principal.id),
            "role": "user",
            "expires_at": (NOW + timedelta(seconds=1)).isoformat(),
        },
    )
    assert resp.status_code == 201
    exch = await admin_client.post("/tokens/exchange", json={"token": resp.json()["token"]})
    assert exch.status_code == 200
    assert [r.name for r in await _rows()] == ["live"]


async def test_post_answers_and_stores_the_utc_instant_of_an_offset_expiry(
    fixed_clock, admin_client
):
    principal = await _make_principal("offset")
    instant = NOW + timedelta(hours=3)
    written = instant.astimezone(timezone(timedelta(hours=-8))).isoformat()
    resp = await admin_client.post(
        "/tokens",
        json={
            "name": "offset",
            "principal_id": str(principal.id),
            "role": "user",
            "expires_at": written,
        },
    )
    assert resp.status_code == 201
    assert _as_utc(resp.json()["expires_at"]) == instant
    [row] = await _rows()
    # SQLite drops tzinfo on read: the fields it kept must be the UTC instant's.
    assert _as_utc(row.expires_at) == instant


async def test_post_with_an_expiry_with_no_utc_equivalent_is_422_not_500(fixed_clock, admin_client):
    principal = await _make_principal("overflow")
    resp = await admin_client.post(
        "/tokens",
        json={
            "name": "far",
            "principal_id": str(principal.id),
            "role": "user",
            "expires_at": "9999-12-31T23:00:00-05:00",
        },
    )
    assert resp.status_code == 422
    assert [(e["loc"], e["msg"]) for e in resp.json()["detail"]] == [
        (["body", "expires_at"], NO_UTC_EQUIVALENT)
    ]
    assert await _rows() == []
