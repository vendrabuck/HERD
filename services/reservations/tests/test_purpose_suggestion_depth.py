"""A reservation stored with a `purpose_suggestion` nested past the depth bound is
answered, never a 500 (RES-PURPOSE-17, issue #1904).

No route stores one: the classifier stores a suggestion only when it nests at most 32
levels (RES-PURPOSE-7), and migration 0019 reset every stored suggestion deeper than
that (RES-PURPOSE-8). Only a row written outside both can be one: by an instance of
the service older than issue #1543 still running beside a migrated one, or by hand.
pydantic serializes a value nested 255 levels and refuses 256, so before this rule the
review list answered 500 for its whole page, and every reservation answer of such a
row answered 500 too (the owner's detail and list, the admin list, the calendar, and
accept, dismiss, and the category PATCH after their commit).

Functional, through the real routes, on rows seeded through the session: every route
that answers a reservation answers the suggestion without the top-level keys that nest
past `JSON_OBJECT_MAX_DEPTH` (63), every other key as stored and in the stored order,
`purpose_suggestion_withheld` true, and one warning naming the reservation, carrying
nothing of the value; a shallow row beside it in the review list, `total`, and paging
are unaffected; the row is not changed. Seeded one past the bound (64), at the
serializer's edge (255 and 256), at 300, and at 2000, past the interpreter's recursion
limit; a suggestion at the bound (63) is answered whole with no warning. Two keys past
the bound still log one warning per answer, and an answer validated once more keeps
its flag.

The writes after a withheld read: accept with a null body takes the STORED
`top_category`, and refuses one that is not a category (a `top_category` nested past
the bound is left out of the answer, so the admin never saw it) with the fixed 422 and
writes nothing; accept with a chosen category writes only that category; dismiss and
Classify now never write the suggestion. No route writes a suggestion from a request.

The Postgres side (the real `json` column) is in
`test_purpose_suggestion_reset_live_pg.py`.
"""

import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from app.database import get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.reservation import Reservation, ReservationStatus, TopologyType
from app.routers.reservations import bearer_scheme
from app.schemas.reservation import PurposeReviewItem, ReservationResponse
from httpx import ASGITransport, AsyncClient

from tests._harness import TestSessionLocal, override_bearer, override_get_db

OWNER_ID = str(uuid.uuid4())
ADMIN_ID = str(uuid.uuid4())
# Written at the innermost level of every deep value: no answer and no log line may
# carry it.
MARKER = "depth-marker-7c41"
ACTION = "purpose_suggestion_withheld"
# The bound as a number, not read from `herd_common.json_depth`, so a change of the
# bound fails here: an object nests at most 63 levels, itself being level 1.
BOUND = 63


def _nested(levels: int) -> Any:
    """A JSON value `levels` levels deep (the value itself is level 1, the marker
    string adds none), objects and arrays alternating from an object."""
    value: Any = MARKER
    for level in range(levels, 0, -1):
        value = {"k": value} if level % 2 else [value]
    return value


# A key whose value nests exactly to the bound inside the stored object: kept.
AT_BOUND_KEY = {"edge": json.loads(json.dumps(_nested(BOUND - 1)).replace(MARKER, "kept"))}
# What every withheld answer holds: the suggestion's shallow keys and the key at the
# bound, in the stored order.
SHALLOW = {
    "distribution": [
        {"category": "training", "probability": 0.3},
        {"category": "qa_regression", "probability": 0.7},
    ],
    "top_category": "qa_regression",
    "pass": "end",
    "model": "test-model",
    "rationale": "r",
    **AT_BOUND_KEY,
}
NEIGHBOUR = {"top_category": "training", "distribution": [], "rationale": "n"}


def _stored(levels: int) -> dict:
    """A suggestion nesting `levels` levels: the shallow keys and a `signals_used` key
    that makes it that deep."""
    return {**SHALLOW, "signals_used": _nested(levels - 1)}


@pytest.fixture(autouse=True)
def _clock():
    """Read the clock when each test starts, never at import (#1561)."""
    global NOW
    NOW = datetime.now(timezone.utc)


def _client_as(sub: str, role: str) -> AsyncClient:
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user_payload] = lambda: {
        "sub": sub,
        "username": "u",
        "role": role,
    }
    app.dependency_overrides[bearer_scheme] = override_bearer
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _seed(
    suggestion: Any, *, suggested_at: datetime | None = None, category: str | None = None
) -> str:
    async with TestSessionLocal() as db:
        res = Reservation(
            id=uuid.uuid4(),
            user_id=uuid.UUID(OWNER_ID),
            owner_name="owner",
            device_ids=[str(uuid.uuid4())],
            topology_type=TopologyType.PHYSICAL,
            purpose="depth",
            start_time=NOW - timedelta(hours=3),
            end_time=NOW - timedelta(hours=1),
            status=ReservationStatus.COMPLETED,
            purpose_category=category,
            purpose_suggestion=suggestion,
            purpose_suggested_at=suggested_at or NOW,
            purpose_classify_requested_at=NOW - timedelta(hours=1),
        )
        db.add(res)
        await db.commit()
        return str(res.id)


async def _row(rid: str) -> dict:
    """Every mapped column of the row, read on a fresh session."""
    async with TestSessionLocal() as db:
        res = await db.get(Reservation, uuid.UUID(rid))
        return {a.key: getattr(res, a.key) for a in Reservation.__mapper__.column_attrs}


def _warnings(caplog) -> list[tuple]:
    return [
        (r.levelno, r.reservation_id, r.getMessage())
        for r in caplog.records
        if getattr(r, "action", None) == ACTION
    ]


def _expected_warning(rid: str) -> tuple:
    return (
        logging.WARNING,
        rid,
        f"Reservation {rid} has a stored purpose_suggestion nested deeper than 63 "
        "levels; answered without the keys that nest past it",
    )


def _assert_nothing_of_the_value_logged(caplog) -> None:
    for record in caplog.records:
        assert MARKER not in record.getMessage()
        assert MARKER not in repr(vars(record))


PAST_BOUND = [64, 255, 256, 300, 2000]


# --- The review list ----------------------------------------------------------------------


@pytest.mark.parametrize("levels", PAST_BOUND, ids=[str(n) for n in PAST_BOUND])
async def test_the_review_list_answers_a_suggestion_stored_past_the_bound_beside_a_shallow_one(
    caplog, levels
):
    """The deep row is answered withheld, the shallow row as stored with the flag
    false, `total` counts both, and a page of one still walks both."""
    shallow_id = await _seed(NEIGHBOUR, suggested_at=NOW - timedelta(minutes=5))
    deep_id = await _seed(_stored(levels))
    before = await _row(deep_id)
    caplog.set_level(logging.INFO)

    async with _client_as(ADMIN_ID, "admin") as ac:
        resp = await ac.get("/admin/purpose-review")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        answers = {
            item["reservation_id"]: (
                item["purpose_suggestion"],
                item["purpose_suggestion_withheld"],
            )
            for item in body["items"]
        }
        assert answers == {deep_id: (SHALLOW, True), shallow_id: (NEIGHBOUR, False)}
        assert list(body["items"][0]["purpose_suggestion"]) == list(SHALLOW)
        assert (body["total"], body["skip"], body["limit"]) == (2, 0, 50)
        assert MARKER not in resp.text
        assert _warnings(caplog) == [_expected_warning(deep_id)]
        _assert_nothing_of_the_value_logged(caplog)

        paged = []
        for skip in (0, 1):
            page = await ac.get("/admin/purpose-review", params={"skip": skip, "limit": 1})
            assert page.status_code == 200, page.text
            assert page.json()["total"] == 2
            paged += [item["reservation_id"] for item in page.json()["items"]]
    assert paged == [deep_id, shallow_id]
    assert await _row(deep_id) == before


# --- Every other answer of a reservation -------------------------------------------------


def _calendar_params() -> dict:
    return {
        "range_start": (NOW - timedelta(days=1)).isoformat(),
        "range_end": (NOW + timedelta(days=1)).isoformat(),
    }


# The review routes of one reservation.
REVIEW = "/admin/purpose-review/{rid}"
NULL_BODY = {"purpose_category": None}
# (name, who, method, path template, request body, how to find the row in the answer).
READS = [
    ("detail", "owner", "GET", "/{rid}", None, "self"),
    ("own-list", "owner", "GET", "/", None, "items"),
    ("admin-list", "admin", "GET", "/?all=true", None, "items"),
    ("calendar", "admin", "GET", "/calendar", None, "list"),
    ("category-patch", "owner", "PATCH", "/{rid}/purpose-category", NULL_BODY, "self"),
    (
        "accept-chosen",
        "admin",
        "POST",
        REVIEW + "/accept",
        {"purpose_category": "training"},
        "self",
    ),
    ("accept-null", "admin", "POST", REVIEW + "/accept", NULL_BODY, "self"),
    ("dismiss", "admin", "POST", REVIEW + "/dismiss", None, "self"),
]
READ_IDS = [r[0] for r in READS]


async def _answer_of(ac: AsyncClient, read: tuple, rid: str) -> tuple[dict, str]:
    _name, _who, method, template, body, where = read
    params = _calendar_params() if template == "/calendar" else None
    resp = await ac.request(method, template.format(rid=rid), json=body, params=params)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    if where == "items":
        data = data["items"]
    if where in ("items", "list"):
        (data,) = [item for item in data if item["id"] == rid]
    return data, resp.text


@pytest.mark.parametrize("levels", [64, 256, 2000], ids=["64", "256", "2000"])
@pytest.mark.parametrize("read", READS, ids=READ_IDS)
async def test_every_reservation_answer_reads_a_suggestion_stored_past_the_bound_withheld(
    caplog, read, levels
):
    """Each route that answers a reservation: the suggestion without the key that nests
    past the bound, the flag true, one warning for the answer, and the stored
    suggestion unchanged (a write route writes only what it names)."""
    rid = await _seed(_stored(levels))
    caplog.set_level(logging.INFO)

    sub = OWNER_ID if read[1] == "owner" else ADMIN_ID
    async with _client_as(sub, read[1] if read[1] == "admin" else "user") as ac:
        answer, raw = await _answer_of(ac, read, rid)

    assert (answer["purpose_suggestion"], answer["purpose_suggestion_withheld"]) == (
        SHALLOW,
        True,
    )
    assert MARKER not in raw
    assert _warnings(caplog) == [_expected_warning(rid)]
    _assert_nothing_of_the_value_logged(caplog)
    assert (await _row(rid))["purpose_suggestion"] == _stored(levels)


@pytest.mark.parametrize("read", READS, ids=READ_IDS)
async def test_a_suggestion_stored_at_the_bound_is_answered_whole_with_no_warning(caplog, read):
    rid = await _seed(_stored(BOUND))
    caplog.set_level(logging.INFO)
    sub = OWNER_ID if read[1] == "owner" else ADMIN_ID
    async with _client_as(sub, read[1] if read[1] == "admin" else "user") as ac:
        answer, _raw = await _answer_of(ac, read, rid)
        review = await ac.get("/admin/purpose-review") if read[1] == "admin" else None
    assert (answer["purpose_suggestion"], answer["purpose_suggestion_withheld"]) == (
        _stored(BOUND),
        False,
    )
    if review is not None and review.json()["items"]:
        (item,) = review.json()["items"]
        assert (item["purpose_suggestion"], item["purpose_suggestion_withheld"]) == (
            _stored(BOUND),
            False,
        )
    assert _warnings(caplog) == []


async def test_a_reservation_with_no_suggestion_answers_the_flag_false(caplog):
    rid = await _seed(None)
    caplog.set_level(logging.INFO)
    async with _client_as(OWNER_ID, "user") as ac:
        resp = await ac.get(f"/{rid}")
    assert resp.status_code == 200, resp.text
    assert (resp.json()["purpose_suggestion"], resp.json()["purpose_suggestion_withheld"]) == (
        None,
        False,
    )
    assert _warnings(caplog) == []


async def test_a_suggestion_with_two_keys_past_the_bound_is_answered_with_one_warning(caplog):
    """Two top-level keys nest past the bound: both are left out, the shallow keys kept,
    and each answer logs one warning for the reservation, never one per key."""
    stored = {**_stored(300), "extra": _nested(BOUND)}
    rid = await _seed(stored)
    caplog.set_level(logging.INFO)

    async with _client_as(ADMIN_ID, "admin") as ac:
        review = await ac.get("/admin/purpose-review")
    async with _client_as(OWNER_ID, "user") as ac:
        detail = await ac.get(f"/{rid}")

    for answer in (review.json()["items"][0], detail.json()):
        assert (answer["purpose_suggestion"], answer["purpose_suggestion_withheld"]) == (
            SHALLOW,
            True,
        )
    assert _warnings(caplog) == [_expected_warning(rid)] * 2
    assert (await _row(rid))["purpose_suggestion"] == stored


def _review_row(rid: uuid.UUID, suggestion: Any) -> dict:
    return {
        "reservation_id": rid,
        "user_id": uuid.UUID(OWNER_ID),
        "purpose": "p",
        "start_time": "2026-12-01T00:00:00Z",
        "end_time": "2026-12-01T01:00:00Z",
        "status": "COMPLETED",
        "purpose_category": None,
        "purpose_suggestion": suggestion,
        "purpose_suggested_at": None,
        "device_count": 1,
    }


def _reservation_row(rid: uuid.UUID, suggestion: Any) -> dict:
    return {
        "id": rid,
        "user_id": uuid.UUID(OWNER_ID),
        "device_ids": [],
        "topology_id": None,
        "topology_type": "PHYSICAL",
        "purpose": "p",
        "start_time": "2026-12-01T00:00:00Z",
        "end_time": "2026-12-01T01:00:00Z",
        "status": "COMPLETED",
        "created_at": "2026-12-01T00:00:00Z",
        "updated_at": "2026-12-01T00:00:00Z",
        "purpose_suggestion": suggestion,
    }


@pytest.mark.parametrize("again", ["dump", "instance"])
@pytest.mark.parametrize(
    "model,row", [(PurposeReviewItem, _review_row), (ReservationResponse, _reservation_row)]
)
def test_an_answer_validated_once_more_keeps_the_flag_and_logs_nothing(caplog, again, model, row):
    """The validator runs when the answer is built from the row: one warning. Validating
    a dump of that answer, or the answer itself, once more sees the answered value: the
    flag stays true, the answered keys stay, and nothing more is logged."""
    rid = uuid.uuid4()
    caplog.set_level(logging.INFO)
    answer = model.model_validate(row(rid, _stored(300)))
    assert (answer.purpose_suggestion, answer.purpose_suggestion_withheld) == (SHALLOW, True)
    assert _warnings(caplog) == [_expected_warning(str(rid))]
    caplog.clear()

    again_answer = model.model_validate(answer.model_dump() if again == "dump" else answer)

    assert (again_answer.purpose_suggestion, again_answer.purpose_suggestion_withheld) == (
        SHALLOW,
        True,
    )
    assert caplog.records == []


# --- Writes after a withheld read --------------------------------------------------------


async def test_accept_null_on_a_withheld_suggestion_takes_the_stored_top_category():
    """The answer the admin saw held `top_category` (a string never nests past the
    bound); accept with a null body writes that stored value, and the suggestion stays
    whole."""
    rid = await _seed(_stored(300))
    async with _client_as(ADMIN_ID, "admin") as ac:
        resp = await ac.post(f"/admin/purpose-review/{rid}/accept", json={"purpose_category": None})
    assert resp.status_code == 200, resp.text
    row = await _row(rid)
    assert (row["purpose_category"], row["purpose_category_set_by"]) == (
        "qa_regression",
        uuid.UUID(ADMIN_ID),
    )
    assert row["purpose_suggestion"] == _stored(300)


async def test_accept_null_refuses_a_top_category_left_out_of_the_answer_and_writes_nothing():
    """A row stored before #1543 can hold a `top_category` that is not a string; one
    nested past the bound is left out of every answer, so the admin never saw it.
    Accept with a null body refuses it with the fixed 422, which names the allowed
    categories and nothing of the value, and the row is not changed."""
    stored = {**SHALLOW, "top_category": _nested(300)}
    rid = await _seed(stored)
    before = await _row(rid)
    async with _client_as(ADMIN_ID, "admin") as ac:
        review = await ac.get("/admin/purpose-review")
        resp = await ac.post(f"/admin/purpose-review/{rid}/accept", json={"purpose_category": None})
    (item,) = review.json()["items"]
    assert "top_category" not in item["purpose_suggestion"]
    assert item["purpose_suggestion_withheld"] is True
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"].startswith("Unknown purpose_category; allowed: ")
    assert MARKER not in resp.text
    assert await _row(rid) == before


async def test_classify_now_on_a_withheld_suggestion_is_409_and_writes_nothing():
    rid = await _seed(_stored(300))
    before = await _row(rid)
    async with _client_as(ADMIN_ID, "admin") as ac:
        resp = await ac.post(f"/admin/purpose-review/{rid}/classify")
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == {"error": "already_suggested"}
    assert await _row(rid) == before
