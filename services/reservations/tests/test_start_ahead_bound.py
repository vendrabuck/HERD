"""How far ahead a new reservation may start (issue #1556, RES-CREATE-19).

`ReservationCreate.validate_window` refuses a `start_time` later than now plus
`RESERVATION_MAX_START_AHEAD_SECONDS` (default 365 days; 0 disables the bound).
Exactly the bound passes and one microsecond more is refused, judged by the
instant whatever offset the start is written in, against the same `now` the
past-grace check reads.

No test here reads the wall clock for a boundary: the schema module's `datetime`
is replaced by a subclass whose `now` answers a fixed instant (`_frozen_clock`),
so the boundary cases hold however long the suite takes. The fixed instant is
taken when each test runs, never at import (#1561).

The functional half goes through `POST /`, `GET /{id}`, `PATCH /{id}`, and
`DELETE /{id}` on the service's real app over the shared in-memory harness, with
inventory and the device status writes patched out as in test_reservations.py.
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from app.config import Settings, settings
from app.database import get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.routers.reservations import bearer_scheme
from app.schemas.reservation import ReservationCreate, start_ahead_text
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from tests._harness import override_bearer, override_get_db

DEFAULT_BOUND = 365 * 24 * 3600
USER_ID = str(uuid.uuid4())
DEVICE = str(uuid.uuid4())
FUTURE_MSG = "Value error, start_time is too far in the future (more than {} after now)"


@contextmanager
def _frozen_clock(instant: datetime):
    """Make the create schema read `instant` as now; yields the clock so a test can
    count its reads."""

    class _Clock(datetime):
        reads = 0

        @classmethod
        def now(cls, tz=None):
            cls.reads += 1
            return instant if tz is None else instant.astimezone(tz)

    with patch("app.schemas.reservation.datetime", _Clock):
        yield _Clock


def _now() -> datetime:
    """A whole-second instant read when the test runs."""
    return datetime.now(timezone.utc).replace(microsecond=0)


def _create(start: datetime, end: datetime | None = None) -> ReservationCreate:
    return ReservationCreate(
        device_ids=[uuid.uuid4()],
        start_time=start,
        end_time=end if end is not None else start + timedelta(hours=1),
    )


def _refusal(start: datetime, end: datetime | None = None) -> str:
    with pytest.raises(ValidationError) as excinfo:
        _create(start, end)
    errors = excinfo.value.errors()
    assert len(errors) == 1, errors
    return errors[0]["msg"]


# -- Unit: the boundary, to the microsecond, for several bounds ------------------------

_OFFSETS = {
    "one second inside": (timedelta(seconds=-1), True),
    "one microsecond inside": (timedelta(microseconds=-1), True),
    "exactly the bound": (timedelta(0), True),
    "one microsecond past": (timedelta(microseconds=1), False),
    "one second past": (timedelta(seconds=1), False),
    "a day past": (timedelta(days=1), False),
}


@pytest.mark.parametrize("bound", [DEFAULT_BOUND, 86400, 90000, 1])
@pytest.mark.parametrize(("offset", "accepted"), _OFFSETS.values(), ids=_OFFSETS.keys())
def test_the_bound_accepts_exactly_now_plus_the_bound_and_refuses_anything_later(
    bound, offset, accepted
):
    now = _now()
    start = now + timedelta(seconds=bound) + offset
    with patch.object(settings, "reservation_max_start_ahead_seconds", bound):
        with _frozen_clock(now):
            if accepted:
                assert _create(start).start_time == start
            else:
                assert _refusal(start) == FUTURE_MSG.format(start_ahead_text(bound))


def test_the_default_bound_is_365_days():
    assert Settings().reservation_max_start_ahead_seconds == DEFAULT_BOUND
    assert settings.reservation_max_start_ahead_seconds == DEFAULT_BOUND


# Every way a start can be written for one instant: an offset either side of UTC, Z,
# and naive (taken as UTC).
_FORMS = {
    "-12:00": timezone(timedelta(hours=-12)),
    "+00:00": timezone.utc,
    "+14:00": timezone(timedelta(hours=14)),
    "naive": None,
}


def _written(instant: datetime, form: str) -> datetime:
    tz = _FORMS[form]
    if tz is None:
        return instant.astimezone(timezone.utc).replace(tzinfo=None)
    return instant.astimezone(tz)


@pytest.mark.parametrize("form", list(_FORMS))
def test_the_boundary_is_judged_by_the_instant_in_every_written_form(form):
    now = _now()
    edge = now + timedelta(seconds=DEFAULT_BOUND)
    with _frozen_clock(now):
        _create(_written(edge, form))
        assert _refusal(_written(edge + timedelta(seconds=1), form)) == FUTURE_MSG.format(
            "365 days"
        )


def test_zero_disables_the_bound_up_to_the_end_of_the_calendar():
    now = _now()
    last_start = datetime(9999, 12, 31, 22, 0, tzinfo=timezone.utc)
    with _frozen_clock(now):
        assert _refusal(last_start) == FUTURE_MSG.format("365 days")
        with patch.object(settings, "reservation_max_start_ahead_seconds", 0):
            assert _create(last_start).start_time == last_start


def test_a_bound_larger_than_a_timedelta_can_hold_refuses_nothing():
    """10**15 s is past timedelta's range; the check compares whole microseconds
    instead of building a timedelta from the bound, so it neither overflows nor
    refuses."""
    now = _now()
    last_start = datetime(9999, 12, 31, 22, 0, tzinfo=timezone.utc)
    with patch.object(settings, "reservation_max_start_ahead_seconds", 10**15):
        with _frozen_clock(now):
            assert _create(last_start).start_time == last_start


def test_validation_reads_the_clock_once_for_both_start_checks():
    """The past-grace check and the ahead check judge the start against one `now`."""
    now = _now()
    with _frozen_clock(now) as clock:
        _create(now + timedelta(days=1))
    assert clock.reads == 1


def test_a_bound_shorter_than_the_grace_still_allows_a_start_now():
    """Any positive bound is honored as written: 1 s leaves only starts from the
    grace before now to one second after it."""
    now = _now()
    with patch.object(settings, "reservation_max_start_ahead_seconds", 1):
        with _frozen_clock(now):
            _create(now - timedelta(seconds=settings.reservation_start_grace_seconds))
            _create(now)
            _create(now + timedelta(seconds=1))
            assert _refusal(now + timedelta(seconds=2)) == FUTURE_MSG.format("1s")


@pytest.mark.parametrize(
    ("seconds", "text"),
    [
        (DEFAULT_BOUND, "365 days"),
        (86400, "1 day"),
        (2 * 86400, "2 days"),
        (90000, "90000s"),
        (3600, "3600s"),
        (1, "1s"),
    ],
)
def test_the_refusal_names_whole_days_in_days_and_anything_else_in_seconds(seconds, text):
    assert start_ahead_text(seconds) == text


# -- Unit: no other window message changed, and the order of the checks ---------------


def test_the_past_and_duration_refusals_keep_their_wording():
    now = _now()
    grace = settings.reservation_start_grace_seconds
    cap = settings.reservation_max_duration_seconds
    with _frozen_clock(now):
        assert _refusal(now - timedelta(seconds=grace + 1)) == (
            f"Value error, start_time is too far in the past (more than {grace}s before now)"
        )
        assert _refusal(now, now + timedelta(seconds=cap + 1)) == (
            f"Value error, reservation duration exceeds the maximum of {cap}s"
        )


def test_a_start_past_the_bound_in_an_over_long_window_gets_the_future_wording():
    """The ahead check runs before the duration cap, so the start is named first."""
    now = _now()
    start = now + timedelta(seconds=DEFAULT_BOUND + 1)
    cap = settings.reservation_max_duration_seconds
    with _frozen_clock(now):
        assert _refusal(start, start + timedelta(seconds=cap + 1)) == FUTURE_MSG.format("365 days")


# -- Unit: the setting refuses a value it cannot honor at startup --------------------


@pytest.mark.parametrize("raw", ["-1", "-31536000", "1.5", "365d", "abc", ""])
def test_a_negative_or_non_integer_setting_stops_startup(monkeypatch, raw):
    monkeypatch.setenv("RESERVATION_MAX_START_AHEAD_SECONDS", raw)
    with pytest.raises(ValidationError) as excinfo:
        Settings()
    assert [e["loc"] for e in excinfo.value.errors()] == [("reservation_max_start_ahead_seconds",)]


@pytest.mark.parametrize(("raw", "value"), [("0", 0), ("1", 1), ("31536000", DEFAULT_BOUND)])
def test_zero_and_positive_integers_are_taken_as_written(monkeypatch, raw, value):
    monkeypatch.setenv("RESERVATION_MAX_START_AHEAD_SECONDS", raw)
    assert Settings().reservation_max_start_ahead_seconds == value


# -- Functional: through the service API ---------------------------------------------


def _auth():
    return {"sub": USER_ID, "username": "aheaduser", "role": "user"}


def _device() -> dict:
    stamp = datetime.now(timezone.utc).isoformat()
    return {
        "id": DEVICE,
        "name": "device-ahead",
        "template_id": str(uuid.uuid4()),
        "template_name": "Firewall",
        "template_icon": None,
        "topology_type": "PHYSICAL",
        "status": "AVAILABLE",
        "field_data": {},
        "exclusive": True,
        "created_at": stamp,
        "updated_at": stamp,
    }


@pytest.fixture
async def client():
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user_payload] = _auth
    app.dependency_overrides[bearer_scheme] = override_bearer
    with (
        patch(
            "app.routers.reservations._fetch_visible_device_ids",
            new=AsyncMock(return_value={DEVICE}),
        ),
        patch(
            "app.services.reservation_service._fetch_devices",
            new=AsyncMock(side_effect=lambda *_a, **_k: [_device()]),
        ),
        patch("app.services.reservation_service._update_device_statuses", new=AsyncMock()),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            yield ac
    app.dependency_overrides.clear()


def _body(start: datetime) -> dict:
    return {
        "device_ids": [DEVICE],
        "purpose": "ahead bound",
        "start_time": start.isoformat(),
        "end_time": (start + timedelta(hours=1)).isoformat(),
    }


async def _listed_ids(client) -> list[str]:
    resp = await client.get("/")
    assert resp.status_code == 200, resp.text
    return [r["id"] for r in resp.json()["items"]]


async def test_create_at_the_bound_is_201_and_one_second_past_is_422_storing_nothing(client):
    now = _now()
    edge = now + timedelta(seconds=DEFAULT_BOUND)
    with _frozen_clock(now):
        past = await client.post("/", json=_body(edge + timedelta(seconds=1)))
        at = await client.post("/", json=_body(edge))
    assert past.status_code == 422, past.text
    assert past.json() == {
        "detail": [{"type": "value_error", "loc": ["body"], "msg": FUTURE_MSG.format("365 days")}]
    }
    assert at.status_code == 201, at.text
    assert at.json()["status"] == "PENDING"
    assert await _listed_ids(client) == [at.json()["id"]]


async def test_create_names_a_configured_bound_and_zero_disables_it(client):
    now = _now()
    start = now + timedelta(days=3650)
    with _frozen_clock(now):
        with patch.object(settings, "reservation_max_start_ahead_seconds", 90000):
            refused = await client.post("/", json=_body(now + timedelta(seconds=90001)))
        with patch.object(settings, "reservation_max_start_ahead_seconds", 0):
            accepted = await client.post("/", json=_body(start))
    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"][0]["msg"] == FUTURE_MSG.format("90000s")
    assert accepted.status_code == 201, accepted.text
    assert await _listed_ids(client) == [accepted.json()["id"]]


async def test_a_reservation_already_beyond_the_bound_stays_readable_editable_cancellable(
    client,
):
    """A row booked while the bound was off (or larger) keeps working once it is on:
    PATCH cannot move a start, so it never meets the bound; a PATCH that names a
    start_time leaves the stored start as it was."""
    now = _now()
    start = now + timedelta(days=800)
    with patch.object(settings, "reservation_max_start_ahead_seconds", 0):
        created = await client.post("/", json=_body(start))
    assert created.status_code == 201, created.text
    rid = created.json()["id"]
    stored_start = created.json()["start_time"]

    got = await client.get(f"/{rid}")
    assert got.status_code == 200, got.text
    assert got.json()["start_time"] == stored_start

    renamed = await client.patch(f"/{rid}", json={"purpose": "still mine"})
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["purpose"] == "still mine"

    new_end = start + timedelta(hours=5)
    extended = await client.patch(f"/{rid}", json={"end_time": new_end.isoformat()})
    assert extended.status_code == 200, extended.text
    assert datetime.fromisoformat(extended.json()["end_time"]).replace(
        tzinfo=timezone.utc
    ) == new_end.replace(tzinfo=timezone.utc)

    moved = await client.patch(
        f"/{rid}",
        json={"start_time": (start + timedelta(days=900)).isoformat(), "purpose": "moved?"},
    )
    assert moved.status_code == 200, moved.text
    assert moved.json()["start_time"] == stored_start

    cancelled = await client.delete(f"/{rid}")
    assert cancelled.status_code == 204, cancelled.text
    after = await client.get(f"/{rid}")
    assert after.json()["status"] == "CANCELLED"
    assert after.json()["start_time"] == stored_start
