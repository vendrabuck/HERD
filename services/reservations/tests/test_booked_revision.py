"""A booking that names the revision of the topology its caller saw (issue #2427; RES-TOPO-7,
RES-TOPO-8, RES-TOPO-9).

Through the create route, with nothing patched between it and the network: respx answers for
inventory and cabling. The two mixed-version tables are here from this service's side: a
cabling from before the answer names a revision, and this service asked by a caller that
names none.
"""

import json
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import respx
from app.config import settings
from app.database import Base, engine, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.outbox import OutboxEvent
from app.models.reservation import Reservation, ReservationStatus
from app.routers.reservations import bearer_scheme
from app.services.reservation_service import (
    CABLING_JUDGED_NO_REVISION,
    CABLING_VALIDATION_ANSWER_UNUSABLE,
)
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests._harness import override_bearer

Session = async_sessionmaker(engine, expire_on_commit=False)

INV = settings.inventory_service_url
CAB = settings.cabling_service_url
OWNER = uuid.uuid4()
DEVICE, OTHER = str(uuid.uuid4()), str(uuid.uuid4())
TOPOLOGY = str(uuid.uuid4())
VERSION = str(uuid.uuid4())
SEEN = 5

CHANGED = {
    "error": "topology_changed",
    "message": (
        "The topology 'Rack 4' was changed after it was read, so nothing was booked; "
        "read it again and book what it holds now"
    ),
}
GONE = {
    "error": "topology_gone",
    "message": "The topology was deleted after it was read, so nothing was booked",
    "current_revision": None,
}


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture
def network(monkeypatch):
    """Inventory answers one shared device; no other call is answered."""
    monkeypatch.setattr(settings, "internal_api_token", "token-2427")
    with respx.mock(assert_all_called=False) as router:
        device = {
            "id": DEVICE,
            "name": "sw-1",
            "topology_type": "PHYSICAL",
            "status": "AVAILABLE",
            "exclusive": False,
        }
        router.post(f"{INV}/devices/batch").respond(200, json={"items": [device]})
        yield router


@pytest.fixture
async def client():
    async def _get_db():
        async with Session() as session:
            yield session

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[bearer_scheme] = override_bearer
    app.dependency_overrides[get_current_user_payload] = lambda: {
        "sub": str(OWNER),
        "username": "owner",
        "role": "admin",
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as made:
        yield made


def _judged(**fields) -> dict:
    """What cabling's internal validate answers for a topology it finds nothing wrong with."""
    return {
        "valid": True,
        "invalid_edges": [],
        "device_ids": [DEVICE],
        "invalid_routes": [],
        "name": "Rack 4",
        "revision": SEEN,
        "version_id": VERSION,
        **fields,
    }


def _without(*names) -> dict:
    return {key: value for key, value in _judged().items() if key not in names}


# What a cabling from before the answer names a revision sends.
OLDER_CABLING = _without("name", "revision", "version_id")


def _cabling_answers(network, status=200, body=None) -> respx.Route:
    return network.post(f"{CAB}/topologies/{TOPOLOGY}/validate/internal").respond(status, json=body)


async def _book(client, *, starts_in=timedelta(days=1), **fields) -> httpx.Response:
    start = datetime.now(timezone.utc) + starts_in
    body = {
        "device_ids": [DEVICE],
        "topology_id": TOPOLOGY,
        "start_time": start.isoformat(),
        "end_time": (start + timedelta(hours=2)).isoformat(),
        **fields,
    }
    return await client.post("/", json=body)


async def _nothing_written() -> bool:
    async with Session() as db:
        rows = await db.scalar(select(func.count()).select_from(Reservation))
        events = await db.scalar(select(func.count()).select_from(OutboxEvent))
        return (rows, events) == (0, 0)


# --- the revision the caller saw ----------------------------------------------------------


@pytest.mark.parametrize("revision", [0, SEEN, 2_147_483_647])
async def test_a_topology_still_at_the_revision_named_is_booked(network, client, revision):
    asked = _cabling_answers(network, body=_judged(revision=revision))
    resp = await _book(client, topology_revision=revision)
    assert resp.status_code == 201, resp.text
    assert asked.call_count == 1
    assert resp.json()["topology_id"] == TOPOLOGY


@pytest.mark.parametrize(("seen", "stored"), [(SEEN, SEEN + 1), (SEEN, SEEN - 1), (0, 1), (1, 0)])
async def test_any_other_revision_is_refused_with_the_stored_one(network, client, seen, stored):
    """Any difference, a lower one included: a topology put back from a backup is not the one
    the caller saw either."""
    asked = _cabling_answers(network, body=_judged(revision=stored))
    resp = await _book(client, topology_revision=seen)
    assert resp.status_code == 409
    assert resp.json() == {"detail": {**CHANGED, "current_revision": stored}}
    assert asked.call_count == 1
    assert await _nothing_written()


@pytest.mark.parametrize(
    "canvas",
    [
        {"device_ids": [DEVICE, OTHER]},
        {"valid": False, "invalid_edges": [{"edge_id": "e", "reason": "unreachable"}]},
        {"valid": False, "invalid_routes": [{"node_id": "n", "reason": "l3_bad"}]},
    ],
    ids=["a device added", "a line with no path", "an invalid route"],
)
async def test_a_changed_topology_is_said_to_be_changed_whatever_its_canvas_holds(
    network, client, canvas
):
    """The 422 of a canvas the caller never saw would send them looking for a device, a line,
    or a route that is not on their screen."""
    _cabling_answers(network, body=_judged(revision=SEEN + 1, **canvas))
    changed = await _book(client, topology_revision=SEEN)
    assert (changed.status_code, changed.json()["detail"]["error"]) == (409, "topology_changed")

    _cabling_answers(network, body=_judged(**canvas))
    as_seen = await _book(client, topology_revision=SEEN)
    assert as_seen.status_code == 422
    assert await _nothing_written()


@pytest.mark.parametrize("seen", [0, SEEN])
async def test_a_topology_that_is_gone_is_refused_only_when_a_revision_was_named(
    network, client, seen
):
    _cabling_answers(network, 404, {"detail": "Topology not found"})
    named = await _book(client, topology_revision=seen)
    assert named.status_code == 409
    assert named.json() == {"detail": GONE}
    assert await _nothing_written()

    assert (await _book(client)).status_code == 201


@pytest.mark.parametrize("body", [{"detail": "Not Found"}, {}, ["Topology not found"]])
async def test_a_404_that_is_not_cablings_own_does_not_say_the_topology_is_gone(
    network, client, body
):
    _cabling_answers(network, 404, body)
    resp = await _book(client, topology_revision=SEEN)
    assert resp.status_code == 503
    assert resp.json() == {"detail": "Cabling validation returned 404"}
    assert await _nothing_written()


@pytest.mark.parametrize("fails", ["no answer", "500", "409"])
async def test_a_cabling_that_does_not_judge_books_nothing(network, client, fails):
    route = network.post(f"{CAB}/topologies/{TOPOLOGY}/validate/internal")
    if fails == "no answer":
        route.mock(side_effect=httpx.ConnectError("x"))
    else:
        route.respond(int(fails), json={"detail": "x"})
    assert (await _book(client, topology_revision=SEEN)).status_code == 503
    assert await _nothing_written()


# --- a cabling from before, and an answer that does not say ---------------------------------

SAYS_NO_REVISION = {
    "an older cabling": OLDER_CABLING,
    "null": _judged(revision=None),
    "text": _judged(revision=str(SEEN)),
    "a fraction": _judged(revision=float(SEEN)),
    "a boolean": _judged(revision=True),
    "a list": _judged(revision=[SEEN]),
    "a version that is no id": _judged(version_id="v7"),
    "a version that is a number": _judged(version_id=7),
}


@pytest.mark.parametrize("body", SAYS_NO_REVISION.values(), ids=SAYS_NO_REVISION.keys())
async def test_an_answer_that_names_no_revision_books_only_a_caller_that_names_none(
    network, client, body, caplog
):
    seen = 1 if body.get("revision") is True else SEEN
    _cabling_answers(network, body=body)
    named = await _book(client, topology_revision=seen)
    assert named.status_code == 503
    assert named.json() == {"detail": CABLING_JUDGED_NO_REVISION}
    assert await _nothing_written()
    actions = [getattr(record, "action", None) for record in caplog.records]
    assert actions.count("cabling_validation_names_no_revision") == 1

    assert (await _book(client)).status_code == 201


async def test_an_answer_unusable_for_every_booking_keeps_its_own_words(network, client):
    _cabling_answers(network, body=_judged(valid="yes"))
    resp = await _book(client, topology_revision=SEEN)
    assert (resp.status_code, resp.json()) == (503, {"detail": CABLING_VALIDATION_ANSWER_UNUSABLE})


# --- a caller that names none ---------------------------------------------------------------


@pytest.mark.parametrize("fields", [{}, {"topology_revision": None}], ids=["left out", "null"])
@pytest.mark.parametrize("body", [OLDER_CABLING, _judged(), _judged(revision=99)])
async def test_a_booking_that_names_no_revision_is_judged_by_the_canvas_alone(
    network, client, fields, body
):
    _cabling_answers(network, body=body)
    assert (await _book(client, **fields)).status_code == 201


@pytest.mark.parametrize(
    ("fields", "said"),
    [
        ({"topology_id": None}, "topology_revision needs the topology_id it is the revision of"),
        ({"topology_id": None, "topology_revision": 0}, "topology_revision needs the topology_id"),
        ({"topology_revision": -1}, "greater than or equal to 0"),
        ({"topology_revision": 2_147_483_648}, "less than or equal to 2147483647"),
        ({"topology_revision": "five"}, "valid integer"),
        ({"topology_revision": 1.5}, "valid integer"),
    ],
    ids=[
        "no topology",
        "no topology, revision 0",
        "negative",
        "over the column",
        "text",
        "fraction",
    ],
)
async def test_a_revision_that_can_be_no_topologys_is_a_422(network, client, fields, said):
    asked = _cabling_answers(network, body=_judged())
    resp = await _book(client, **{"topology_revision": SEEN, **fields})
    assert resp.status_code == 422
    assert said in resp.text
    assert asked.call_count == 0
    assert await _nothing_written()


# --- the drawing is the revision's ------------------------------------------------------------


@pytest.mark.parametrize(
    ("named", "version", "made_from"),
    [(SEEN, VERSION, VERSION), (SEEN, None, None), (None, VERSION, None)],
    ids=["named", "named, a topology with no version", "not named"],
)
async def test_a_booking_that_starts_now_makes_its_fork_from_the_version_judged(
    network, client, named, version, made_from
):
    """The topology can be saved again between the judgment and the fork: with a revision
    named, the fork is still made of what was judged. Without one, cabling picks the newest
    version itself, as before."""
    _cabling_answers(network, body=_judged(version_id=version))
    forks = network.post(f"{CAB}/internal/forks").respond(
        201, json={"fork_id": str(uuid.uuid4()), "version_number": 1}
    )
    resp = await _book(client, starts_in=timedelta(0), topology_revision=named)
    assert (resp.status_code, resp.json()["status"]) == (201, ReservationStatus.ACTIVE.value)
    (sent,) = [json.loads(call.request.content) for call in forks.calls]
    assert (sent["parent_topology_id"], sent["parent_version_id"]) == (TOPOLOGY, made_from)


async def test_a_scheduled_booking_makes_no_fork_yet(network, client):
    _cabling_answers(network, body=_judged())
    forks = network.post(f"{CAB}/internal/forks").respond(201, json={"version_number": 1})
    resp = await _book(client, topology_revision=SEEN)
    assert (resp.status_code, resp.json()["status"]) == (201, ReservationStatus.PENDING.value)
    assert forks.call_count == 0
