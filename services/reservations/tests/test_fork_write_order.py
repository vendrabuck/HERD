"""A canvas write forwarded to cabling carries its place among its page session's canvases
the moment its commit must start by, and the version it was made from (issues #2425, #2426,
and #2387; RES-FORK-26, TOPO-ORDER-1, TOPO-ORDER-2, TOPO-ORDER-4).

Through the real routes and the real transport helper; only the network under httpx is
faked, so what is judged is what cabling would be sent and how long this service waits.
"""

import json
import uuid
from datetime import datetime, timezone

import httpx
import pytest
import respx
from app.config import settings
from app.main import app
from app.models.outbox import OutboxEvent
from app.models.reservation import ReservationStatus
from app.services import reservation_service
from herd_common.fork_canvas_origin import MAX_FORK_VERSION
from herd_common.fork_write_order import MAX_CANVAS_NUMBER
from sqlalchemy import func, select

from tests._harness import TestSessionLocal
from tests.test_fork_endpoints import OWNER_ID, _client_as, _clock, _insert_reservation  # noqa: F401

VERSION_ID = str(uuid.uuid4())
CANVAS = {"nodes": [], "edges": []}
ORDER = {"session_id": str(uuid.uuid4()), "number": 7}
ORIGIN = {"version": 4, "canvas_id": str(uuid.uuid4())}
SAVED = {"fork_id": str(uuid.uuid4()), "version_number": 2, "released": [], "built": []}

# Each canvas write: method, path below the reservation, the caller's own body, and the
# seconds its commit has to start.
WRITES = {
    "draft": ("PUT", "/fork/canvas", {"canvas_data": CANVAS}, 10),
    "save": ("POST", "/fork/save", {"canvas_data": CANVAS}, 20),
    "restore": ("POST", f"/fork/versions/{VERSION_ID}/restore", {}, 10),
}
EVERY_WRITE = pytest.mark.parametrize("write", WRITES)


@pytest.fixture
def cabling(monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", "write-order-token")
    with respx.mock(assert_all_called=False) as router:
        yield router.route()
    app.dependency_overrides.clear()


async def _write(write: str, extra: dict) -> httpx.Response:
    method, path, body, _seconds = WRITES[write]
    rid = await _insert_reservation(status=ReservationStatus.ACTIVE)
    async with _client_as(OWNER_ID) as ac:
        return await ac.request(method, f"/{rid}{path}", json={**body, **extra})


@EVERY_WRITE
async def test_the_order_is_passed_on_and_the_wait_outlasts_the_time_the_write_has(cabling, write):
    cabling.mock(return_value=httpx.Response(200, json=SAVED))
    before = datetime.now(timezone.utc)
    resp = await _write(write, {"write_order": ORDER})
    after = datetime.now(timezone.utc)
    assert resp.status_code == 200, resp.text
    sent = cabling.calls.last.request
    body = json.loads(sent.content)
    assert body["write_order"] == ORDER
    apply_by = datetime.fromisoformat(body["apply_by"])
    assert apply_by.tzinfo is not None  # cabling answers 422 to a time with no zone
    seconds = WRITES[write][3]
    assert before.timestamp() + seconds <= apply_by.timestamp() <= after.timestamp() + seconds
    # Every phase of the request is bounded alone, and each may be the one that runs out.
    margin = reservation_service.FORK_WRITE_MARGIN_SECONDS
    assert margin > 0
    assert set(sent.extensions["timeout"].values()) == {seconds + margin}


@EVERY_WRITE
@pytest.mark.parametrize("extra", [{}, {"write_order": None}], ids=["absent", "null"])
async def test_a_caller_that_names_no_session_is_forwarded_without_an_order(cabling, write, extra):
    """A page loaded before the upgrade, the seed tool, or a script."""
    cabling.mock(return_value=httpx.Response(200, json=SAVED))
    resp = await _write(write, extra)
    assert resp.status_code == 200, resp.text
    body = json.loads(cabling.calls.last.request.content)
    assert "write_order" not in body
    assert body["apply_by"]


@EVERY_WRITE
@pytest.mark.parametrize("origin", [ORIGIN, {"version": 4}], ids=["with an id", "without"])
async def test_the_version_the_canvas_was_made_from_is_passed_on(cabling, write, origin):
    cabling.mock(return_value=httpx.Response(200, json=SAVED))
    resp = await _write(write, {"made_from": origin})
    assert resp.status_code == 200, resp.text
    assert json.loads(cabling.calls.last.request.content)["made_from"] == origin


@EVERY_WRITE
@pytest.mark.parametrize("extra", [{}, {"made_from": None}], ids=["absent", "null"])
async def test_a_caller_that_names_no_version_is_forwarded_without_one(cabling, write, extra):
    """Cabling stores its save whatever was committed since."""
    cabling.mock(return_value=httpx.Response(200, json=SAVED))
    resp = await _write(write, extra)
    assert resp.status_code == 200, resp.text
    assert "made_from" not in json.loads(cabling.calls.last.request.content)


@EVERY_WRITE
@pytest.mark.parametrize(
    "origin",
    [
        *({"version": n} for n in (0, -1, MAX_FORK_VERSION + 1, 1.5, "1", True, None)),
        {"canvas_id": ORIGIN["canvas_id"]},
        {"version": 1, "canvas_id": "not-a-uuid"},
        [],
        4,
    ],
    ids=str,
)
async def test_a_version_out_of_shape_is_422_and_nothing_is_forwarded(cabling, write, origin):
    resp = await _write(write, {"made_from": origin})
    assert resp.status_code == 422, resp.text
    assert not cabling.called


async def test_a_save_refused_for_a_newer_version_is_relayed_whole_and_stages_nothing(cabling):
    line = {"device_a_id": "a", "port_a": "1", "device_b_id": "b", "port_b": None}
    detail = {
        "error": "fork_version_changed",
        "message": "A newer version was committed",
        "current_version": 5,
        "current_version_id": str(uuid.uuid4()),
        "released_lines": [line],
        "released_routes": [{"device_id": "a", "destination": "10.0.0.0/24"}],
    }
    cabling.mock(return_value=httpx.Response(409, json={"detail": detail}))
    resp = await _write("save", {"made_from": ORIGIN})
    assert (resp.status_code, resp.json()) == (409, {"detail": detail})
    async with TestSessionLocal() as db:
        assert await db.scalar(select(func.count()).select_from(OutboxEvent)) == 0


async def test_a_restore_with_no_body_at_all_is_still_forwarded(cabling):
    cabling.mock(return_value=httpx.Response(200, json={}))
    rid = await _insert_reservation(status=ReservationStatus.ACTIVE)
    async with _client_as(OWNER_ID) as ac:
        resp = await ac.post(f"/{rid}/fork/versions/{VERSION_ID}/restore")
    assert resp.status_code == 200, resp.text
    assert set(json.loads(cabling.calls.last.request.content)) == {"apply_by"}


@EVERY_WRITE
async def test_the_callers_own_apply_by_is_not_passed_on(cabling, write):
    cabling.mock(return_value=httpx.Response(200, json=SAVED))
    resp = await _write(write, {"apply_by": "2999-01-01T00:00:00Z"})
    assert resp.status_code == 200, resp.text
    assert not json.loads(cabling.calls.last.request.content)["apply_by"].startswith("2999")


@EVERY_WRITE
@pytest.mark.parametrize(
    "order",
    [
        {"session_id": "not-a-uuid", "number": 1},
        {"session_id": "x" * 100_000, "number": 1},
        {"session_id": ORDER["session_id"]},
        {"number": 1},
        *(
            {"session_id": ORDER["session_id"], "number": number}
            for number in (0, -1, MAX_CANVAS_NUMBER + 1, 10**30, 1.5, "1", True, None)
        ),
        [],
        "7",
    ],
    ids=str,
)
async def test_an_order_out_of_shape_is_422_and_nothing_is_forwarded(cabling, write, order):
    resp = await _write(write, {"write_order": order})
    assert resp.status_code == 422, resp.text
    assert not cabling.called


@EVERY_WRITE
async def test_a_write_cabling_gave_up_as_too_late_is_503_with_its_words(cabling, write):
    detail = {"error": "fork_write_expired", "message": "this attempt was not stored"}
    cabling.mock(return_value=httpx.Response(409, json={"detail": detail}))
    resp = await _write(write, {"write_order": ORDER})
    assert (resp.status_code, resp.json()) == (503, {"detail": detail})
    async with TestSessionLocal() as db:
        assert await db.scalar(select(func.count()).select_from(OutboxEvent)) == 0


@EVERY_WRITE
async def test_a_canvas_older_than_the_stored_one_stays_a_409(cabling, write):
    detail = {"error": "fork_canvas_superseded", "message": "a newer one is stored"}
    cabling.mock(return_value=httpx.Response(409, json={"detail": detail}))
    resp = await _write(write, {"write_order": ORDER})
    assert (resp.status_code, resp.json()) == (409, {"detail": detail})
