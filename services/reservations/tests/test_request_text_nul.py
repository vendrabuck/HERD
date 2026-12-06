"""Every request string the reservations service takes is classified, and each one
bound for a text column refuses a NUL character (issue #1764, RES-CREATE-21).

PostgreSQL refuses a NUL in a bound text value (SQLSTATE 22021), in a write or in a
WHERE clause; SQLite takes one, so these unit tests pin the refusal at the request.
`CLASSIFICATION` is the space: the walk over the app's routes
(`herd_common.column_text.request_text_fields`) must find exactly these leaves, and each
leaf classified as bound for a text or jsonb column must carry the refusal.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from app.main import app
from app.models.reservation import Reservation
from herd_common.column_text import (
    CANVAS,
    FIXED_SET,
    NOT_STORED,
    NUL_TEXT_MESSAGE,
    NUL_TEXT_TYPE,
    TEXT_COLUMN,
    classification_problems,
    request_text_fields,
)
from sqlalchemy import select

from tests._harness import TestSessionLocal

_CANVAS = (CANVAS, "forwarded to cabling, whose canvas check judges it (TOPO-SHAPE)")
_CATEGORY = (FIXED_SET, "the configured taxonomy, checked before any write or query")
CLASSIFICATION = {
    "ReservationCreate.purpose": (TEXT_COLUMN, "reservations.purpose"),
    "ReservationCreate.purpose_category": _CATEGORY,
    "ReservationUpdate.purpose": (TEXT_COLUMN, "reservations.purpose"),
    "PurposeCategoryUpdate.purpose_category": _CATEGORY,
    "PurposeReviewAcceptBody.purpose_category": _CATEGORY,
    "ProvisionResultRequest.error": (NOT_STORED, "only its class name is logged"),
    "ForkCanvasBody.canvas_data{key}": _CANVAS,
    "ForkCanvasBody.canvas_data{value}": _CANVAS,
    "ForkSaveBody.canvas_data{key}": _CANVAS,
    "ForkSaveBody.canvas_data{value}": _CANVAS,
    "GET / query search": (TEXT_COLUMN, "matched against reservations.purpose"),
    "GET / query purpose_category": _CATEGORY,
    "GET /admin/purpose-review query category": (
        TEXT_COLUMN,
        "compared with the suggestion's top_category, read as text",
    ),
    "GET /reports/utilization.csv query section": (FIXED_SET, "the section pattern"),
}


def test_every_request_string_is_classified_and_column_bound_text_refuses_a_nul():
    assert classification_problems(request_text_fields(app), CLASSIFICATION) == []


ADMIN = {"sub": str(uuid.uuid4()), "username": "admin", "role": "admin"}
NUL_TEXT = ["\x00", "lab\x00", "\x00lab"]


def _nul_items(resp) -> list[tuple]:
    assert resp.status_code == 422, resp.text
    return [(e["type"], e["loc"], e["msg"]) for e in resp.json()["detail"]]


async def _reservation_count() -> int:
    async with TestSessionLocal() as session:
        return len((await session.execute(select(Reservation))).scalars().all())


@pytest.mark.parametrize("text", NUL_TEXT)
async def test_a_create_with_a_nul_purpose_is_a_422_and_stores_nothing(make_client, text):
    start = datetime.now(timezone.utc) + timedelta(hours=1)
    async with make_client(ADMIN) as client:
        resp = await client.post(
            "/",
            json={
                "device_ids": [str(uuid.uuid4())],
                "start_time": start.isoformat(),
                "end_time": (start + timedelta(hours=2)).isoformat(),
                "purpose": text,
            },
        )
    assert _nul_items(resp) == [(NUL_TEXT_TYPE, ["body", "purpose"], NUL_TEXT_MESSAGE)]
    assert await _reservation_count() == 0


@pytest.mark.parametrize("text", NUL_TEXT)
async def test_an_update_with_a_nul_purpose_is_a_422(make_client, text):
    async with make_client(ADMIN) as client:
        resp = await client.patch(f"/{uuid.uuid4()}", json={"purpose": text})
    assert _nul_items(resp) == [(NUL_TEXT_TYPE, ["body", "purpose"], NUL_TEXT_MESSAGE)]


@pytest.mark.parametrize("text", NUL_TEXT)
@pytest.mark.parametrize(("path", "name"), [("/", "search"), ("/admin/purpose-review", "category")])
async def test_a_filter_holding_a_nul_is_a_422_naming_it(make_client, text, path, name):
    async with make_client(ADMIN) as client:
        resp = await client.get(path, params={name: text})
    assert _nul_items(resp) == [(NUL_TEXT_TYPE, ["query", name], NUL_TEXT_MESSAGE)]
