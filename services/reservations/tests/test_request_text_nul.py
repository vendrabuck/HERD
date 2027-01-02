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
from app.database import Base
from app.main import app
from app.models.reservation import Reservation
from herd_common.column_text import (
    CANVAS,
    COMPARED_WITH_TEXT,
    FIXED_SET,
    NOT_STORED,
    classification_problems,
    column_coverage_problems,
    nul_text_refusal,
    request_text_fields,
    written_to,
)
from sqlalchemy import select

from tests._harness import TestSessionLocal

_CANVAS = (CANVAS, "forwarded to cabling, whose canvas check judges it (TOPO-SHAPE)")
_CATEGORY = (FIXED_SET, "the configured taxonomy, checked before any write or query")
CLASSIFICATION = {
    "ReservationCreate.purpose": written_to(Reservation.purpose),
    "ReservationCreate.purpose_category": _CATEGORY,
    "ReservationUpdate.purpose": written_to(Reservation.purpose),
    "LongRunningDeclaration.note": written_to(Reservation.long_running_note),
    "PurposeCategoryUpdate.purpose_category": _CATEGORY,
    "PurposeReviewAcceptBody.purpose_category": _CATEGORY,
    "ProvisionResultRequest.error": (NOT_STORED, "only its class name is logged"),
    "ForkCanvasBody.canvas_data{key}": _CANVAS,
    "ForkCanvasBody.canvas_data{value}": _CANVAS,
    "ForkSaveBody.canvas_data{key}": _CANVAS,
    "ForkSaveBody.canvas_data{value}": _CANVAS,
    "GET / query search": (COMPARED_WITH_TEXT, "matched against reservations.purpose"),
    "GET / query purpose_category": _CATEGORY,
    "GET /admin/purpose-review query category": (
        COMPARED_WITH_TEXT,
        "compared with the suggestion's top_category, read as text",
    ),
    "GET /reports/utilization.csv query section": (FIXED_SET, "the section pattern"),
}


# The `String(n)` columns no request string is written to, each with the reason
# (issue #1803).
COLUMN_EXEMPTIONS = {
    "reservations.owner_name": (
        "the caller's username from the token, which auth holds to users.username varchar(100)"
    ),
    "reservation_devices.device_name": (
        "the device's name from inventory, held to the column by usable_device_name"
    ),
    "reservations.provision_stage": "a ProvisionStage, parsed from execution's event",
    "reservations.provision_failure": "a ProvisionFailure the service names in its own code",
    "outbox.subject": "a NATS subject the service names in its own code",
}


def test_every_request_string_is_classified_and_column_bound_text_refuses_a_nul():
    assert classification_problems(request_text_fields(app), CLASSIFICATION) == []


def test_every_string_column_is_written_by_a_classified_leaf_or_exempt():
    assert column_coverage_problems(Base.metadata, CLASSIFICATION, COLUMN_EXEMPTIONS) == []


ADMIN = {"sub": str(uuid.uuid4()), "username": "admin", "role": "admin"}
NUL_TEXT = ["\x00", "lab\x00", "\x00lab"]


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
    assert (resp.status_code, resp.json()) == (422, nul_text_refusal("body", "purpose"))
    assert await _reservation_count() == 0


@pytest.mark.parametrize("text", NUL_TEXT)
async def test_an_update_with_a_nul_purpose_is_a_422(make_client, text):
    async with make_client(ADMIN) as client:
        resp = await client.patch(f"/{uuid.uuid4()}", json={"purpose": text})
    assert (resp.status_code, resp.json()) == (422, nul_text_refusal("body", "purpose"))


@pytest.mark.parametrize("text", NUL_TEXT)
@pytest.mark.parametrize(("path", "name"), [("/", "search"), ("/admin/purpose-review", "category")])
async def test_a_filter_holding_a_nul_is_a_422_naming_it(make_client, text, path, name):
    async with make_client(ADMIN) as client:
        resp = await client.get(path, params={name: text})
    assert (resp.status_code, resp.json()) == (422, nul_text_refusal("query", name))
