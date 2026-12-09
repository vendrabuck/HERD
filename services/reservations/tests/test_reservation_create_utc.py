"""A create's start_time and end_time are judged and stored as the UTC instant they name.

`ReservationCreate` converts each of them to UTC once, at the schema (a value with an
offset is converted, a naive value is taken as UTC, the project's standing decision),
so nothing after the schema ever sees a naive value or a non-UTC offset (RES-CREATE-20).
Before that conversion a naive start passed the schema's window checks and then failed
the create path's "starts now" subtraction against an aware `now`: a 500. The tests
below require the answer, the stored row, the response, the flip, the event, and the
conflict decision to be a function of the instant alone, and they enumerate the space
instead of sampling it: every written form in FORMS against each field, every pair of
forms for the two fields, and both sides of each boundary.

The calendar's `range_start` and `range_end` take the same rule (RES-CAL-4), so the
last section runs the calendar's half-open window through every form.

The functional tests go through `POST /`, `GET /{id}`, and `GET /calendar` on the
service's real app over the shared in-memory harness, with inventory and the device
status writes patched out as in test_reservations.py. SQLite hands a stored value back
naive, in UTC, so a stored or returned value is compared as the instant it names.
"""

from __future__ import annotations

import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from app.config import settings
from app.database import get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.outbox import OutboxEvent
from app.models.reservation import Reservation, ReservationStatus, TopologyType
from app.routers.reservations import bearer_scheme
from app.schemas.reservation import UTC_RANGE_TEXT, ReservationCreate
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy import select

from tests._harness import TestSessionLocal, override_bearer, override_get_db

UTC = timezone.utc
US = timedelta(microseconds=1)
FIELDS = ("start_time", "end_time")
USER_ID = str(uuid.uuid4())
OTHER_USER = uuid.uuid4()
DEVICE = str(uuid.uuid4())
DEFAULT_BOUND = 365 * 24 * 3600
FUTURE_MSG = "Value error, start_time is too far in the future (more than {} after now)"

# One instant, written every way a client can write it. "Z" and "+00:00" are the same
# offset in two spellings; "naive" carries none and is taken as UTC. -23:59 and +23:59
# are the widest offsets the request parser accepts.
FORMS = {
    "-23:59": timezone(-timedelta(hours=23, minutes=59)),
    "-08:00": timezone(timedelta(hours=-8)),
    "-00:30": timezone(-timedelta(minutes=30)),
    "+00:00": UTC,
    "Z": UTC,
    "+05:30": timezone(timedelta(hours=5, minutes=30)),
    "+14:00": timezone(timedelta(hours=14)),
    "+23:59": timezone(timedelta(hours=23, minutes=59)),
    "naive": None,
}


def render(instant: datetime, form: str) -> str:
    """`instant` (aware) as the ISO 8601 text a client would send in `form`."""
    tz = FORMS[form]
    if tz is None:
        return instant.astimezone(UTC).replace(tzinfo=None).isoformat()
    text = instant.astimezone(tz).isoformat()
    return text.replace("+00:00", "Z") if form == "Z" else text


def _utc(value: datetime | str) -> datetime:
    """A stored or returned value as the aware UTC instant it names (SQLite: naive UTC)."""
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _now() -> datetime:
    """An instant read when the test runs, never at import."""
    return datetime.now(UTC)


def _overflow_text(field: str) -> str:
    return f"{field} must fall between {UTC_RANGE_TEXT} once converted to UTC"


@contextmanager
def _frozen_schema_clock(instant: datetime):
    """Make the create schema read `instant` as now."""

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant if tz is None else instant.astimezone(tz)

    with patch("app.schemas.reservation.datetime", _Clock):
        yield


def _schema(start: str, end: str) -> ReservationCreate:
    return ReservationCreate.model_validate(
        {"device_ids": [str(uuid.uuid4())], "start_time": start, "end_time": end}
    )


def _errors(start: str, end: str) -> list[tuple]:
    with pytest.raises(ValidationError) as caught:
        _schema(start, end)
    return [(e["loc"], e["msg"]) for e in caught.value.errors()]


# --- the schema: each field, every form ---------------------------------------------


@pytest.mark.parametrize("form", list(FORMS))
@pytest.mark.parametrize("field", FIELDS)
def test_schema_converts_each_field_in_every_form_to_its_utc_instant(field, form):
    start = _now().replace(microsecond=1) + timedelta(days=1)
    instants = {"start_time": start, "end_time": start + timedelta(hours=1)}
    texts = {name: render(value, "+00:00") for name, value in instants.items()}
    texts[field] = render(instants[field], form)

    value = getattr(_schema(texts["start_time"], texts["end_time"]), field)

    assert value == instants[field]
    assert value.tzinfo is not None
    assert value.utcoffset() == timedelta(0)
    assert value.isoformat() == instants[field].isoformat()


@pytest.fixture
def host_zone_far_from_utc(monkeypatch):
    """Run with the process's local zone at a fixed -12:00 (POSIX TZ, no zone files)."""
    if not hasattr(time, "tzset"):
        pytest.skip("time.tzset is POSIX only")
    monkeypatch.setenv("TZ", "XST12")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_a_naive_create_time_is_utc_not_the_host_zone(host_zone_far_from_utc):
    start = _now().replace(microsecond=0) + timedelta(days=2)
    assert start.replace(tzinfo=None).astimezone(UTC) != start  # the fixture took effect
    end = start + timedelta(hours=1)

    data = _schema(render(start, "naive"), render(end, "naive"))

    assert (data.start_time, data.end_time) == (start, end)


# Every pair of forms for the two fields: the order check and the duration cap compare
# the instants, never the written text, and never raise on a naive and aware pair.
PAIRS = [(s, e) for s in FORMS for e in FORMS]


@pytest.mark.parametrize(("start_form", "end_form"), PAIRS)
def test_every_pair_of_forms_is_judged_by_the_instants(start_form, end_form):
    start = _now().replace(microsecond=0) + timedelta(days=1)
    cap = settings.reservation_max_duration_seconds
    s = render(start, start_form)

    assert _errors(s, render(start, end_form)) == [
        (("end_time",), "Value error, end_time must be after start_time")
    ]
    assert _schema(s, render(start + US, end_form)).end_time == start + US
    assert _schema(s, render(start + timedelta(seconds=cap), end_form)).end_time == (
        start + timedelta(seconds=cap)
    )
    assert _errors(s, render(start + timedelta(seconds=cap) + US, end_form)) == [
        ((), f"Value error, reservation duration exceeds the maximum of {cap}s")
    ]


@pytest.mark.parametrize("form", list(FORMS))
def test_the_past_grace_and_the_start_ahead_bound_are_judged_by_the_instant(form):
    now = _now().replace(microsecond=0)
    grace = settings.reservation_start_grace_seconds
    oldest = now - timedelta(seconds=grace)
    edge = now + timedelta(seconds=DEFAULT_BOUND)
    with _frozen_schema_clock(now):
        assert _schema(render(oldest, form), render(now + timedelta(hours=1), form)).start_time == (
            oldest
        )
        assert _errors(render(oldest - US, form), render(now + timedelta(hours=1), form)) == [
            ((), f"Value error, start_time is too far in the past (more than {grace}s before now)")
        ]
        assert _schema(render(edge, form), render(edge + timedelta(hours=1), form)).start_time == (
            edge
        )
        assert _errors(render(edge + US, form), render(edge + timedelta(hours=1), form)) == [
            ((), FUTURE_MSG.format("365 days"))
        ]


@pytest.mark.parametrize(
    ("field", "text"),
    [
        ("start_time", "0001-01-01T00:00:00+05:00"),
        ("start_time", "0001-01-01T04:59:59.999999+05:00"),
        ("end_time", "9999-12-31T23:00:00-05:00"),
        ("end_time", "9999-12-31T23:59:59.999999-00:30"),
    ],
)
def test_a_create_time_with_no_utc_equivalent_is_a_validation_error(field, text):
    start = render(_now() + timedelta(hours=1), "Z")
    texts = {"start_time": start, "end_time": render(_now() + timedelta(hours=2), "Z")}
    texts[field] = text
    with patch.object(settings, "reservation_max_duration_seconds", 0):
        assert _errors(texts["start_time"], texts["end_time"]) == [
            ((field,), _overflow_text(field))
        ]


@pytest.mark.parametrize(
    "text",
    [
        "9999-12-31T23:59:59.999999Z",
        "9999-12-31T18:59:59.999999-05:00",
        "9999-12-31T23:59:59.999999",
    ],
)
def test_an_end_time_at_the_edge_of_the_utc_range_is_accepted(text):
    start = render(_now() + timedelta(hours=1), "Z")
    with patch.object(settings, "reservation_max_duration_seconds", 0):
        assert _schema(start, text).end_time == datetime.max.replace(tzinfo=UTC)


# --- through the real create route ----------------------------------------------------


def _auth():
    return {"sub": USER_ID, "username": "utcuser", "role": "user"}


def _device(exclusive: bool = True) -> dict:
    stamp = datetime.now(UTC).isoformat()
    return {
        "id": DEVICE,
        "name": "device-utc",
        "template_id": str(uuid.uuid4()),
        "template_name": "Firewall",
        "template_icon": None,
        "topology_type": "PHYSICAL",
        "status": "AVAILABLE",
        "field_data": {},
        "exclusive": exclusive,
        "created_at": stamp,
        "updated_at": stamp,
    }


@pytest.fixture
def exclusive():
    """Whether the one booked device is exclusive; a test overrides it by parametrizing."""
    return True


@pytest.fixture
async def route(exclusive):
    """A client on the real app, and the mock that stands for the inventory flip."""
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user_payload] = _auth
    app.dependency_overrides[bearer_scheme] = override_bearer
    flip = AsyncMock()
    with (
        patch(
            "app.routers.reservations._fetch_visible_device_ids",
            new=AsyncMock(return_value={DEVICE}),
        ),
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(side_effect=lambda *_a, **_k: [_device(exclusive)]),
        ),
        patch("app.services.reservation_service._update_device_statuses", new=flip),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            yield ac, flip
    app.dependency_overrides.clear()


def _body(start: datetime, end: datetime, start_form: str, end_form: str | None = None) -> dict:
    return {
        "device_ids": [DEVICE],
        "purpose": "utc create",
        "start_time": render(start, start_form),
        "end_time": render(end, end_form or start_form),
    }


async def _row(rid: str) -> Reservation:
    async with TestSessionLocal() as s:
        return (
            await s.execute(select(Reservation).where(Reservation.id == uuid.UUID(rid)))
        ).scalar_one()


async def _created_events() -> list[dict]:
    async with TestSessionLocal() as s:
        rows = (
            (
                await s.execute(
                    select(OutboxEvent).where(OutboxEvent.subject == "herd.reservations.created")
                )
            )
            .scalars()
            .all()
        )
    return [r.payload for r in rows]


async def _outcome(client, body: dict) -> tuple:
    """Everything a create decides, as a function of what it stored and answered."""
    resp = await client.post("/", json=body)
    if resp.status_code != 201:
        return (resp.status_code, resp.json())
    created = resp.json()
    got = await client.get(f"/{created['id']}")
    assert got.status_code == 200, got.text
    row = await _row(created["id"])
    return (
        resp.status_code,
        created["status"],
        _utc(created["start_time"]),
        _utc(created["end_time"]),
        _utc(got.json()["start_time"]),
        _utc(got.json()["end_time"]),
        _utc(row.start_time),
        _utc(row.end_time),
    )


# Mixed pairs as well as each form for both fields: a naive start with an offset end,
# and the reverse, were a TypeError in the schema's order check before the conversion.
ROUTE_FORMS = [(f, f) for f in FORMS] + [
    ("naive", "+05:30"),
    ("-08:00", "naive"),
    ("naive", "Z"),
    ("+14:00", "-23:59"),
]


@pytest.mark.parametrize(("start_form", "end_form"), ROUTE_FORMS)
async def test_a_scheduled_create_answers_and_stores_the_instant_in_every_form(
    route, start_form, end_form
):
    client, flip = route
    start = _now().replace(microsecond=123456) + timedelta(days=3)
    end = start + timedelta(hours=4)

    outcome = await _outcome(client, _body(start, end, start_form, end_form))

    assert outcome == (201, "PENDING", start, end, start, end, start, end)
    flip.assert_not_awaited()
    assert await _created_events() == []


@pytest.mark.parametrize("exclusive", [True, False], ids=["exclusive", "non_exclusive"])
@pytest.mark.parametrize(("start_form", "end_form"), ROUTE_FORMS)
async def test_a_start_now_in_every_form_takes_the_start_now_path(
    route, exclusive, start_form, end_form
):
    """The naive form used to fail exactly here: the "starts now" decision."""
    client, flip = route
    start = _now()
    end = start + timedelta(hours=1)

    outcome = await _outcome(client, _body(start, end, start_form, end_form))

    assert outcome == (201, "ACTIVE", start, end, start, end, start, end)
    if exclusive:
        # Devices reserved before the 201: the start-now path, not the scheduled one.
        flip.assert_awaited_once_with([uuid.UUID(DEVICE)], "RESERVED", raise_on_failure=True)
    else:
        flip.assert_not_awaited()
    events = await _created_events()
    assert [(_utc(e["start_time"]), _utc(e["end_time"])) for e in events] == [(start, end)]


@pytest.mark.parametrize("form", list(FORMS))
async def test_a_start_past_the_bound_is_refused_in_every_form(route, form):
    client, _flip = route
    now = _now().replace(microsecond=0)
    edge = now + timedelta(seconds=DEFAULT_BOUND)
    with _frozen_schema_clock(now):
        past = await client.post("/", json=_body(edge + US, edge + timedelta(hours=1), form))
        at = await client.post("/", json=_body(edge, edge + timedelta(hours=1), form))
    assert past.status_code == 422, past.text
    assert past.json() == {
        "detail": [{"type": "value_error", "loc": ["body"], "msg": FUTURE_MSG.format("365 days")}]
    }
    assert at.status_code == 201, at.text
    assert (at.json()["status"], _utc(at.json()["start_time"])) == ("PENDING", edge)


async def _insert_other(start: datetime, end: datetime) -> uuid.UUID:
    rid = uuid.uuid4()
    async with TestSessionLocal() as s:
        s.add(
            Reservation(
                id=rid,
                user_id=OTHER_USER,
                device_ids=[DEVICE],
                topology_type=TopologyType.PHYSICAL,
                purpose="theirs",
                start_time=start,
                end_time=end,
                status=ReservationStatus.PENDING,
            )
        )
        await s.commit()
    return rid


def _conflict(held_start: datetime, held_end: datetime) -> dict:
    """The 409 body: the refusal sentence unchanged, and beside it (issue #1939) the
    device's run, in UTC whatever form the request was written in."""

    def z(dt: datetime) -> str:
        return dt.isoformat().replace("+00:00", "Z")

    return {
        "detail": f"Time conflict: devices ['{DEVICE}'] already reserved in the requested window",
        "conflicts": [
            {
                "device_id": str(DEVICE),
                "free_at": z(held_end),
                "free_at_is_lower_bound": False,
                "busy": [{"start_time": z(held_start), "end_time": z(held_end)}],
            }
        ],
    }


@pytest.mark.parametrize("form", list(FORMS))
async def test_the_conflict_check_is_judged_by_the_instant_in_every_form(route, form):
    """Another booking on the exclusive device from B: a window ending at B is free
    (half-open), one ending a microsecond later conflicts."""
    client, _flip = route
    b = _now().replace(microsecond=0) + timedelta(days=2)
    await _insert_other(b, b + timedelta(hours=2))

    overlapping = await client.post("/", json=_body(b - timedelta(hours=1), b + US, form))
    adjacent = await client.post("/", json=_body(b - timedelta(hours=1), b, form))
    after = await client.post("/", json=_body(b + timedelta(hours=2), b + timedelta(hours=3), form))

    assert (overlapping.status_code, overlapping.json()) == (
        409,
        _conflict(b, b + timedelta(hours=2)),
    )
    assert adjacent.status_code == 201, adjacent.text
    assert after.status_code == 201, after.text


@pytest.mark.parametrize(
    ("field", "text"),
    [("start_time", "0001-01-01T00:00:00+05:00"), ("end_time", "9999-12-31T23:00:00-05:00")],
)
async def test_route_answers_422_for_a_create_time_with_no_utc_equivalent(route, field, text):
    client, flip = route
    body = _body(_now() + timedelta(hours=1), _now() + timedelta(hours=2), "Z")
    body[field] = text
    with patch.object(settings, "reservation_max_duration_seconds", 0):
        resp = await client.post("/", json=body)
    assert resp.status_code == 422, resp.text
    assert resp.json() == {
        "detail": [{"type": "value_error", "loc": ["body", field], "msg": _overflow_text(field)}]
    }
    flip.assert_not_awaited()
    async with TestSessionLocal() as s:
        assert (await s.execute(select(Reservation))).scalars().all() == []


# --- the calendar's range bounds (RES-CAL-4) -------------------------------------------


@pytest.fixture
async def admin_client():
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user_payload] = lambda: {
        "sub": USER_ID,
        "username": "admin",
        "role": "admin",
    }
    app.dependency_overrides[bearer_scheme] = override_bearer
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


async def _calendar_ids(client, range_start: str, range_end: str) -> list[str]:
    resp = await client.get(
        "/calendar", params={"range_start": range_start, "range_end": range_end}
    )
    assert resp.status_code == 200, resp.text
    return [r["id"] for r in resp.json()]


@pytest.mark.parametrize(("start_form", "end_form"), ROUTE_FORMS)
async def test_the_calendar_window_is_judged_by_the_instant_in_every_form(
    admin_client, start_form, end_form
):
    """A row [S, E): the window [a, b) holds it when a < E and b > S."""
    s = _now().replace(microsecond=0) + timedelta(days=1)
    e = s + timedelta(hours=2)
    rid = str(await _insert_other(s, e))
    far = timedelta(days=3)

    async def ids(a: datetime, b: datetime) -> list[str]:
        return await _calendar_ids(admin_client, render(a, start_form), render(b, end_form))

    assert await ids(s - far, s) == []
    assert await ids(s - far, s + US) == [rid]
    assert await ids(e, e + far) == []
    assert await ids(e - US, e + far) == [rid]


@pytest.mark.parametrize(
    ("field", "text"),
    [
        ("range_start", "0001-01-01T00:00:00+05:00"),
        ("range_end", "9999-12-31T23:00:00-05:00"),
    ],
)
async def test_the_calendar_answers_422_for_a_bound_with_no_utc_equivalent(
    admin_client, field, text
):
    params = {
        "range_start": render(_now(), "Z"),
        "range_end": render(_now() + timedelta(days=1), "Z"),
    }
    params[field] = text
    resp = await admin_client.get("/calendar", params=params)
    assert resp.status_code == 422, resp.text
    assert resp.json() == {"detail": _overflow_text(field)}
