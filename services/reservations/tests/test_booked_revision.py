"""A booking that names the revision of the topology its caller saw (issues #2427 and #2553;
RES-TOPO-7, RES-TOPO-8, RES-TOPO-9), and one whose topology is deleted meanwhile (issue #2669;
RES-TOPO-10, RES-TOPO-11).

Through the create route, with nothing patched between it and the network: respx answers for
inventory and cabling. The two mixed-version tables are here from this service's side: a
cabling from before the answer names a revision, and this service asked by a caller that
names none.
"""

import ast
import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
import respx
from app.config import settings
from app.database import Base, engine, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.outbox import OutboxEvent
from app.models.owed_release import OwedRelease
from app.models.reservation import Reservation, ReservationStatus
from app.routers.reservations import bearer_scheme
from app.services import reservation_service
from app.services.reservation_service import (
    CABLING_JUDGED_NO_REVISION,
    CABLING_VALIDATION_ANSWER_UNUSABLE,
)
from app.tasks import expiration
from herd_common.fork_parent import FORK_PARENT_VERSION_GONE_ERROR
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests._harness import override_bearer

Session = async_sessionmaker(engine, expire_on_commit=False)

INV = settings.inventory_service_url
CAB = settings.cabling_service_url
OWNER = uuid.uuid4()
DEVICE, OTHER = str(uuid.uuid4()), str(uuid.uuid4())
TOPOLOGY = str(uuid.uuid4())
VERSION = str(uuid.uuid4())
# What a booking asks cabling once its row is stored.
STAYS = f"{CAB}/topologies/{TOPOLOGY}/stored/internal"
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
    """Inventory answers one shared device, and cabling that the topology is still stored; no
    other call is answered."""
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
        router.get(STAYS).respond(200, json={"topology_id": TOPOLOGY})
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


@pytest.mark.parametrize("seen", [0, SEEN, None])
async def test_a_topology_that_is_gone_is_refused_whatever_revision_was_named(
    network, client, seen
):
    _cabling_answers(network, 404, {"detail": "Topology not found"})
    resp = await _book(client, topology_revision=seen)
    assert resp.status_code == 409
    assert resp.json() == {"detail": GONE}
    assert await _nothing_written()


@pytest.mark.parametrize("seen", [SEEN, None])
@pytest.mark.parametrize("body", [{"detail": "Not Found"}, {}, ["Topology not found"]])
async def test_a_404_that_is_not_cablings_own_does_not_say_the_topology_is_gone(
    network, client, body, seen
):
    _cabling_answers(network, 404, body)
    resp = await _book(client, topology_revision=seen)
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


# --- the version judged is stored with the booking ----------------------------------------------

NOW, TOMORROW = timedelta(0), timedelta(days=1)
WITHIN_THE_GRACE = timedelta(seconds=settings.reservation_start_grace_seconds / 2)
TEMPLATE = str(uuid.uuid4())
AN_INSTANCE = {"dynamic_requests": [{"template_id": TEMPLATE}]}


@pytest.fixture
def one_template(network):
    body = {"id": TEMPLATE, "template_type": "dynamic", "name": "vm"}
    network.get(f"{INV}/templates/{TEMPLATE}").respond(200, json=body)


async def _stored(rid: str) -> Reservation:
    async with Session() as db:
        return await db.get(Reservation, uuid.UUID(rid))


@pytest.mark.parametrize(
    ("starts_in", "fields", "version", "stored"),
    [
        (NOW, {"topology_revision": SEEN}, VERSION, VERSION),
        (NOW, {"topology_revision": SEEN, **AN_INSTANCE}, VERSION, VERSION),
        (WITHIN_THE_GRACE, {"topology_revision": SEEN}, VERSION, VERSION),
        (NOW, {"topology_revision": SEEN}, None, None),
        (NOW, {}, VERSION, None),
        (NOW, AN_INSTANCE, VERSION, None),
        (TOMORROW, {"topology_revision": SEEN}, VERSION, None),
        (TOMORROW, {"topology_revision": SEEN, **AN_INSTANCE}, VERSION, None),
        (TOMORROW, {}, VERSION, None),
    ],
    ids=[
        "now, named",
        "now, named, with an instance",
        "within the grace, named",
        "now, named, a topology with no version",
        "now, not named",
        "now, not named, with an instance",
        "scheduled, named",
        "scheduled, named, with an instance",
        "scheduled, not named",
    ],
)
async def test_the_version_is_stored_by_the_insert_of_the_booking(
    network, client, one_template, starts_in, fields, version, stored
):
    """By the one INSERT: no other statement names the column, so none can be lost."""
    asked = _cabling_answers(network, body=_judged(version_id=version))
    network.post(f"{CAB}/internal/forks").respond(201, json={"version_number": 1})
    writes: list[str] = []

    def note(_conn, _cursor, statement, *_rest):
        if "booked_topology_version_id" in statement and not statement.startswith("SELECT"):
            writes.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", note)
    try:
        resp = await _book(client, starts_in=starts_in, **fields)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", note)
    assert resp.status_code == 201, resp.text
    row = await _stored(resp.json()["id"])
    assert row.booked_topology_version_id == (uuid.UUID(stored) if stored else None)
    assert [w.split(" (")[0] for w in writes] == ["INSERT INTO reservations"]
    # The whole judgment of what the topology holds now: no routing pass left out, no version.
    assert [dict(call.request.url.params) for call in asked.calls] == [{}]


# --- every step that makes a fork sends the version stored (issue #2553) ------------------------


@pytest.fixture
def forget_the_sweeps_memory():
    """What the sweep remembers of a reservation lives in its process."""

    def forget():
        expiration._fork_backstop_attempts.clear()
        expiration._fork_backstop_last_asked.clear()
        reservation_service._fork_membership_refused.clear()

    forget()
    yield
    forget()


async def _the_provision_result(client, rid):
    return await client.post(
        f"/internal/{rid}/provision-result",
        json={"succeeded": True, "device_ids": []},
        headers={"X-Internal-Token": settings.internal_api_token},
    )


async def _the_sweep(_client, _rid):
    await expiration._backstop_missing_forks(set())


async def _the_first_read(client, rid):
    return await client.get(f"/{rid}/fork")


STEPS = {
    "provision result": _the_provision_result,
    "sweep": _the_sweep,
    "first read": _the_first_read,
}


async def _booked(step: str, version: str | None) -> str:
    """A reservation as a create leaves it when `step` is the one that makes its fork."""
    start = datetime.now(timezone.utc) - timedelta(minutes=1)
    waits = step == "provision result"
    async with Session() as db:
        row = Reservation(
            user_id=OWNER,
            topology_id=uuid.UUID(TOPOLOGY),
            booked_topology_version_id=uuid.UUID(version) if version else None,
            topology_type="PHYSICAL",
            start_time=start,
            end_time=start + timedelta(hours=2),
            status=ReservationStatus.PENDING_PROVISION if waits else ReservationStatus.ACTIVE,
        )
        row.add_devices([uuid.UUID(DEVICE)], {})
        db.add(row)
        await db.commit()
        return str(row.id)


@pytest.fixture
def no_waits(monkeypatch):
    """The waits between the three tries of an activation, left out."""
    real = reservation_service.retry_with_backoff

    async def at_once(fn, **kwargs):
        return await real(fn, **{**kwargs, "initial_delay": 0.0})

    monkeypatch.setattr(reservation_service, "retry_with_backoff", at_once)


@pytest.fixture
def forks(network, forget_the_sweeps_memory, no_waits):
    """Cabling's fork routes: no reservation has a fork, until a test says otherwise."""
    network.get(url__regex=rf"{CAB}/internal/forks/[0-9a-f-]+$").respond(
        404, json={"detail": "Fork not found"}
    )
    network.post(url__regex=rf"{CAB}/internal/forks/[0-9a-f-]+/archive$").respond(204)
    return network.post(f"{CAB}/internal/forks")


def _named(forks: respx.Route) -> set[tuple[str, str | None]]:
    sent = [json.loads(call.request.content) for call in forks.calls]
    return {(body["parent_topology_id"], body["parent_version_id"]) for body in sent}


@pytest.mark.parametrize("version", [VERSION, None], ids=["stored", "a row without one"])
@pytest.mark.parametrize("step", STEPS)
async def test_each_step_sends_the_version_stored(forks, client, step, version):
    forks.respond(201, json={"fork_id": str(uuid.uuid4()), "version_number": 1})
    await STEPS[step](client, await _booked(step, version))
    assert forks.call_count == 1
    assert _named(forks) == {(TOPOLOGY, version)}


ANSWERS = {
    "no answer": httpx.ConnectError("refused"),
    "late": httpx.ReadTimeout("too late"),
    "a 500": httpx.Response(500),
    "a 503": httpx.Response(503, json={"detail": "busy"}),
    "a 403": httpx.Response(403, json={"detail": "Invalid internal token"}),
    "a 404": httpx.Response(404, json={"detail": "Not Found"}),
    "a list": httpx.Response(201, json=[]),
    "no version number": httpx.Response(201, json={"fork_id": str(uuid.uuid4())}),
    "not JSON": httpx.Response(201, content=b"<html>"),
    "a claimed port": httpx.Response(
        409, json={"detail": {"conflicts": [{"device_id": DEVICE, "port": "p1"}]}}
    ),
}


@pytest.mark.parametrize("answer", ANSWERS)
@pytest.mark.parametrize("step", STEPS)
async def test_whatever_cabling_answers_every_later_try_names_the_same_version(
    forks, client, step, answer
):
    """The step's own tries, then the sweep, then a read: none names another version or
    leaves it out."""
    said = ANSWERS[answer]
    how = {"side_effect": said} if isinstance(said, Exception) else {"return_value": said}
    forks.mock(**how)
    rid = await _booked(step, VERSION)
    await STEPS[step](client, rid)
    first = forks.call_count
    assert first >= 1
    await _the_sweep(client, rid)
    await _the_first_read(client, rid)
    assert forks.call_count >= first + 2
    assert _named(forks) == {(TOPOLOGY, VERSION)}


@pytest.mark.parametrize("step", STEPS)
async def test_a_reservation_cancelled_while_cabling_answers_is_asked_for_no_other_version(
    forks, client, step
):
    async def cancelled_meanwhile(_request):
        async with Session() as db:
            await db.execute(
                update(Reservation).values(
                    status=ReservationStatus.CANCELLED, ended_at=datetime.now(timezone.utc)
                )
            )
            await db.commit()
        return httpx.Response(201, json={"version_number": 1})

    forks.mock(side_effect=cancelled_meanwhile)
    rid = await _booked(step, VERSION)
    await STEPS[step](client, rid)
    await _the_sweep(client, rid)
    await _the_first_read(client, rid)
    assert forks.call_count == 1
    assert _named(forks) == {(TOPOLOGY, VERSION)}
    assert (await _stored(rid)).status == ReservationStatus.CANCELLED


# --- the version is gone ------------------------------------------------------------------------


async def _told() -> list[tuple[str, bool]]:
    async with Session() as db:
        rows = (await db.execute(select(OutboxEvent.payload))).scalars()
        return [
            (p["reason"], p["retrying"])
            for p in rows
            if p.get("event") == reservation_service.WIRING_REFUSED_EVENT
        ]


@pytest.mark.parametrize("step", [*STEPS, "create"])
async def test_a_version_that_is_gone_leaves_no_fork_and_tells_the_owner_once(
    network, forks, client, step
):
    """Cabling refuses, so no fork is made of another version. The reservation says why, and
    the sweep does not ask again."""
    detail = {"error": FORK_PARENT_VERSION_GONE_ERROR, "message": "gone"}
    forks.respond(409, json={"detail": detail})
    if step == "create":
        _cabling_answers(network, body=_judged())
        made = await _book(client, starts_in=NOW, topology_revision=SEEN)
        assert made.status_code == 201, made.text
        rid = made.json()["id"]
    else:
        rid = await _booked(step, VERSION)
        await STEPS[step](client, rid)
    if step == "first read":
        # A read marks nothing in the sweep's memory, so the sweep asks once itself.
        await _the_sweep(client, rid)
    asked = forks.call_count
    await _the_sweep(client, rid)
    assert forks.call_count == asked
    shown = (await client.get(f"/{rid}")).json()
    assert shown["status"] == ReservationStatus.ACTIVE.value
    refusal = shown["wiring_refusal"]
    assert (refusal["reason"], refusal["retrying"], refusal["ports"]) == (
        "topology_gone",
        False,
        [],
    )
    assert (await _the_first_read(client, rid)).status_code == 503
    assert await _told() == [("topology_gone", False)]
    assert _named(forks) == {(TOPOLOGY, VERSION)}


# --- before the fork is made, a device-set change is judged by the version it will be of --------


@pytest.mark.parametrize("version", [VERSION, None], ids=["stored", "a row without one"])
async def test_a_device_set_change_without_a_fork_is_judged_by_the_version_stored(
    network, forks, client, version
):
    network.post(url__regex=rf"{CAB}/internal/forks/[0-9a-f-]+/validate$").respond(
        404, json={"detail": "Fork not found"}
    )
    judge = _cabling_answers(network, body=_judged(device_ids=[DEVICE, OTHER], revision=None))
    rid = await _booked("sweep", version)
    async with Session() as db:
        row = await db.get(Reservation, uuid.UUID(rid))
        row.add_devices([uuid.UUID(OTHER)], {})
        await db.commit()
    refused = await client.patch(f"/{rid}", json={"device_ids": [DEVICE]})
    assert (refused.status_code, refused.json()["detail"]["error"]) == (
        400,
        "topology_device_not_member",
    )
    (asked,) = judge.calls
    wanted = {"l3": "0"} if version is None else {"l3": "0", "version_id": version}
    assert dict(asked.request.url.params) == wanted


async def test_a_device_set_change_is_judged_by_nothing_when_the_version_stored_is_gone(
    network, forks, client
):
    """No fork will be made, so no canvas has a say: the owner may let devices go. The
    refusal the reservation shows stays."""
    network.post(url__regex=rf"{CAB}/internal/forks/[0-9a-f-]+/validate$").respond(
        404, json={"detail": "Fork not found"}
    )
    judge = _cabling_answers(network, 404, {"detail": "Topology not found"})
    forks.respond(409, json={"detail": {"error": FORK_PARENT_VERSION_GONE_ERROR}})
    rid = await _booked("sweep", VERSION)
    async with Session() as db:
        row = await db.get(Reservation, uuid.UUID(rid))
        row.add_devices([uuid.UUID(OTHER)], {})
        await db.commit()
    await _the_sweep(client, rid)
    network.put(url__regex=rf"{CAB}/internal/forks/[0-9a-f-]+/device-set$").respond(204)
    kept = await client.patch(f"/{rid}", json={"device_ids": [DEVICE]})
    assert kept.status_code == 200, kept.text
    assert kept.json()["device_ids"] == [DEVICE]
    assert kept.json()["wiring_refusal"]["reason"] == "topology_gone"
    assert [dict(call.request.url.params)["version_id"] for call in judge.calls] == [VERSION]


# --- one place ----------------------------------------------------------------------------------


def _bodies_of_fork_creates(tree: ast.AST) -> list[str | None]:
    """What gives each POST to `/internal/forks` its body: the name of the function called
    for it in the call itself, or None for anything else, a body left out included."""
    bodies: list[str | None] = []
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call):
            continue
        # The last part of an f-string is the end of the address it builds.
        ends = [a.values[-1] if isinstance(a, ast.JoinedStr) else a for a in call.args]
        texts = [a.value for a in ends if isinstance(a, ast.Constant) and isinstance(a.value, str)]
        posts = "POST" in texts or (
            isinstance(call.func, ast.Attribute) and call.func.attr == "post"
        )
        if not posts or not any(text.endswith("/internal/forks") for text in texts):
            continue
        given = [k.value for k in call.keywords if k.arg in ("json", "json_body")]
        made = given[0] if given else None
        named = isinstance(made, ast.Call) and isinstance(made.func, ast.Name)
        bodies.append(made.func.id if named else None)
    return bodies


def test_the_version_is_written_once_and_sent_from_one_place():
    """In the functions of `app/`: `create_reservation` alone gives the column a value, by
    keyword; none assigns the attribute, keys a dict with it, or has the column's name as a
    string of its own; `_fork_create_body` alone has `parent_version_id` as a string of its own
    or passes it by keyword. Anywhere in `app/`, a call that posts to an address written in it
    that ends in `/internal/forks` calls `_fork_create_body` for its body, so a sender that
    leaves the version out is seen too. Not seen: a name or an address built at run time or
    kept in a variable, a name inside a longer string (SQL text), and what is done to a body
    or a `DeviceSet` before or after it is made."""
    app_dir = Path(reservation_service.__file__).resolve().parents[1]
    column, field = "booked_topology_version_id", "parent_version_id"
    writes, sends, bodies = [], [], []
    for path in sorted(app_dir.rglob("*.py")):
        tree = ast.parse(path.read_text())
        bodies += _bodies_of_fork_creates(tree)
        for function in ast.walk(tree):
            if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(function):
                if isinstance(node, ast.keyword) and node.arg == column:
                    writes.append(function.name)
                if isinstance(node, ast.Attribute) and node.attr == column:
                    if not isinstance(node.ctx, ast.Load):
                        writes.append(function.name)
                if isinstance(node, ast.Constant) and node.value == column:
                    writes.append(function.name)
                if isinstance(node, ast.Dict):
                    keys = [k.attr for k in node.keys if isinstance(k, ast.Attribute)]
                    writes += [function.name] * keys.count(column)
                if isinstance(node, ast.Constant) and node.value == field:
                    sends.append(function.name)
                if isinstance(node, ast.keyword) and node.arg == field:
                    sends.append(function.name)
    assert writes == ["create_reservation"]
    assert sends == ["_fork_create_body"]
    assert set(bodies) == {"_fork_create_body"}


def test_the_scan_sees_a_fork_create_that_leaves_the_version_out():
    """Both ways this service sends one, with a body of the sender's own, and no body."""
    helper = "_fork_create_body(r, t, c, devices, instances)"
    own = '{"reservation_id": r, "parent_topology_id": t, **devices.as_fields()}'
    direct = 'client.post(f"{url}/internal/forks", json=%s)'
    through = '_cabling_fork_call("POST", "/internal/forks", json_body=%s)'
    for sender in (direct, through):
        assert _bodies_of_fork_creates(ast.parse(sender % helper)) == ["_fork_create_body"]
        assert _bodies_of_fork_creates(ast.parse(sender % own)) == [None]
    bare = '_cabling_fork_call("POST", "/internal/forks")'
    assert _bodies_of_fork_creates(ast.parse(bare)) == [None]
    for other in (
        '_cabling_fork_call("GET", "/internal/forks")',
        '_cabling_fork_call("POST", f"/internal/forks/{rid}/save", json_body={})',
        'client.get(f"{url}/internal/forks", params=page)',
    ):
        assert _bodies_of_fork_creates(ast.parse(other)) == [], other


# --- the topology is deleted while it is booked (issue #2669) ------------------------------------

TOPOLOGY_GONE = httpx.Response(404, json={"detail": "Topology not found"})
LIVE = {
    ReservationStatus.PENDING,
    ReservationStatus.PENDING_PROVISION,
    ReservationStatus.ACTIVE,
}
# What a booking has beside its topology. An exclusive device is set RESERVED, and an instance
# is asked for, only once cabling has answered.
CARRIES = {
    "a shared device": (False, {}),
    "an exclusive device": (True, {}),
    "an instance": (False, AN_INSTANCE),
    "both": (True, AN_INSTANCE),
}


@pytest.fixture
def statuses(network, one_template):
    """Each status sent to inventory for a device."""
    sent: list[str] = []

    def written(request):
        body = json.loads(request.content)
        sent.append(body["status"])
        answer = {"device_ids": body["device_ids"], "write_number": body["write_number"]}
        return httpx.Response(200, json=answer)

    network.post(f"{INV}/devices/status/batch").mock(side_effect=written)
    return sent


def _the_device_is(network, exclusive: bool) -> None:
    device = {
        "id": DEVICE,
        "name": "sw-1",
        "topology_type": "PHYSICAL",
        "status": "AVAILABLE",
        "exclusive": exclusive,
    }
    network.post(f"{INV}/devices/batch").respond(200, json={"items": [device]})
    network.get(f"{INV}/devices/{DEVICE}/internal").respond(200, json=device)


async def _rows_and_events() -> tuple[list[Reservation], list[str]]:
    async with Session() as db:
        rows = (await db.execute(select(Reservation))).scalars().all()
        subjects = (await db.execute(select(OutboxEvent.subject))).scalars().all()
        return list(rows), sorted(s.removeprefix("herd.reservations.") for s in subjects)


@pytest.mark.parametrize("named", [{"topology_revision": SEEN}, {}], ids=["revision", "none"])
@pytest.mark.parametrize("starts_in", [NOW, TOMORROW], ids=["now", "scheduled"])
@pytest.mark.parametrize("carries", CARRIES)
async def test_a_booking_whose_topology_is_deleted_meanwhile_is_refused(
    network, forks, client, statuses, named, starts_in, carries
):
    """Cabling judges the topology, then deletes it: its delete asks this service just before
    the booking is stored, and nothing blocks it yet. From then on the topology is gone."""
    exclusive, fields = CARRIES[carries]
    _the_device_is(network, exclusive)

    async def judged_then_deleted(_request):
        headers = {"X-Internal-Token": settings.internal_api_token}
        asked = await client.get(f"/internal/by-topology/{TOPOLOGY}", headers=headers)
        assert asked.json() == []
        network.get(STAYS).mock(return_value=TOPOLOGY_GONE)
        return httpx.Response(200, json=_judged())

    network.post(f"{CAB}/topologies/{TOPOLOGY}/validate/internal").mock(
        side_effect=judged_then_deleted
    )
    booked = await _book(client, starts_in=starts_in, **named, **fields)
    assert (booked.status_code, booked.json()) == (409, {"detail": GONE})
    (row,), events = await _rows_and_events()
    assert (row.status, events) == (ReservationStatus.FAILED, [])
    assert row.ended_at is not None
    # The release its hold owes, of a device that nothing was written for.
    assert statuses == (["AVAILABLE"] if exclusive and starts_in == NOW else [])
    assert forks.call_count == 0
    async with Session() as db:
        assert await db.scalar(select(func.count()).select_from(OwedRelease)) == 0


UNUSABLE = {
    "no answer": httpx.ConnectError("refused"),
    "late": httpx.ReadTimeout("too late"),
    "a 500": httpx.Response(500),
    "a 403": httpx.Response(403, json={"detail": "Invalid internal token"}),
    "a 404 of a cabling without the route": httpx.Response(404, json={"detail": "Not Found"}),
    "a 404 with no body": httpx.Response(404),
    "a list": httpx.Response(200, json=[TOPOLOGY]),
    "an empty object": httpx.Response(200, json={}),
    "another topology": httpx.Response(200, json={"topology_id": OTHER}),
    "not JSON": httpx.Response(200, content=b"<html>"),
    "a 204": httpx.Response(204),
    "a 202 that names it": httpx.Response(202, json={"topology_id": TOPOLOGY}),
}


@pytest.mark.parametrize("starts_in", [NOW, TOMORROW], ids=["now", "scheduled"])
@pytest.mark.parametrize("answer", UNUSABLE)
async def test_a_cabling_that_does_not_say_is_a_503_and_books_nothing(
    network, forks, client, statuses, answer, starts_in
):
    """Not knowing is neither "gone", which would send the caller to another topology, nor
    "there"."""
    _the_device_is(network, True)
    _cabling_answers(network, body=_judged())
    said = UNUSABLE[answer]
    network.get(STAYS).mock(
        **{"side_effect" if isinstance(said, Exception) else "return_value": said}
    )
    resp = await _book(client, starts_in=starts_in, topology_revision=SEEN)
    assert resp.status_code == 503
    assert "abling" in resp.json()["detail"]
    (row,), events = await _rows_and_events()
    assert (row.status, events) == (ReservationStatus.FAILED, [])
    assert "RESERVED" not in statuses
    assert forks.call_count == 0


@pytest.mark.parametrize("starts_in", [NOW, TOMORROW], ids=["now", "scheduled"])
@pytest.mark.parametrize("carries", CARRIES)
async def test_cabling_is_asked_once_with_the_row_stored_and_before_anything_is_done_for_it(
    network, forks, client, statuses, starts_in, carries
):
    """A delete can see the row by then, so a topology that is there stays there."""
    exclusive, fields = CARRIES[carries]
    _the_device_is(network, exclusive)
    _cabling_answers(network, body=_judged())
    forks.respond(201, json={"fork_id": str(uuid.uuid4()), "version_number": 1})
    seen = []

    async def asked(_request):
        (row,), events = await _rows_and_events()
        seen.append((row.status, events, list(statuses), forks.call_count))
        return httpx.Response(200, json={"topology_id": TOPOLOGY})

    network.get(STAYS).mock(side_effect=asked)
    resp = await _book(client, starts_in=starts_in, **fields)
    assert resp.status_code == 201, resp.text
    stored = ReservationStatus.PENDING if starts_in else ReservationStatus.PENDING_PROVISION
    assert seen == [(stored, [], [], 0)]

    (row,), events = await _rows_and_events()
    if starts_in:
        assert (row.status, events, statuses) == (ReservationStatus.PENDING, [], [])
    elif fields:
        assert (row.status, events) == (
            ReservationStatus.PENDING_PROVISION,
            ["provision_requested"],
        )
    else:
        assert row.status == ReservationStatus.ACTIVE
        assert events == ["created", "wiring_changed"]
    assert statuses == (["RESERVED"] if exclusive and not starts_in else [])


async def test_a_booking_without_a_topology_asks_nothing(network, client):
    asked = network.get(url__regex=rf"{CAB}/.*").respond(500)
    resp = await _book(client, starts_in=NOW, topology_id=None)
    assert (resp.status_code, resp.json()["status"]) == (201, ReservationStatus.ACTIVE.value)
    assert asked.call_count == 0


async def _moved_to(status: ReservationStatus) -> None:
    """Another writer moves the one row there is."""
    async with Session() as db:
        await db.execute(update(Reservation).values(status=status))
        await db.commit()


@pytest.mark.parametrize(
    ("answer", "starts_in", "moved_to", "said"),
    [
        ("there", NOW, ReservationStatus.CANCELLED, 201),
        ("gone", NOW, ReservationStatus.CANCELLED, 409),
        ("a 500", NOW, ReservationStatus.CANCELLED, 503),
        ("gone", TOMORROW, ReservationStatus.CANCELLED, 409),
        ("a 500", TOMORROW, ReservationStatus.CANCELLED, 503),
        # The sweep began to start it, and asks for itself.
        ("a 500", TOMORROW, ReservationStatus.PENDING_PROVISION, 201),
        ("gone", TOMORROW, ReservationStatus.PENDING_PROVISION, 409),
    ],
)
async def test_a_row_another_writer_moved_meanwhile_is_left_as_it_is(
    network, forks, client, statuses, answer, starts_in, moved_to, said
):
    answers = {
        "there": httpx.Response(200, json={"topology_id": TOPOLOGY}),
        "gone": TOPOLOGY_GONE,
        "a 500": httpx.Response(500),
    }
    _cabling_answers(network, body=_judged())

    async def moved_first(_request):
        await _moved_to(moved_to)
        return answers[answer]

    network.get(STAYS).mock(side_effect=moved_first)
    resp = await _book(client, starts_in=starts_in, topology_revision=SEEN)
    assert resp.status_code == said, resp.text
    if said == 201:
        assert resp.json()["status"] == moved_to.value
    (row,), events = await _rows_and_events()
    assert (row.status, events, statuses, forks.call_count) == (moved_to, [], [], 0)


async def _due(**columns) -> uuid.UUID:
    """A scheduled booking of the topology whose start has come."""
    start = datetime.now(timezone.utc) - timedelta(minutes=1)
    async with Session() as db:
        row = Reservation(
            user_id=OWNER,
            topology_id=uuid.UUID(TOPOLOGY),
            topology_type="PHYSICAL",
            start_time=start,
            end_time=start + timedelta(hours=2),
            status=ReservationStatus.PENDING,
            **columns,
        )
        row.add_devices([uuid.UUID(DEVICE)], {})
        db.add(row)
        await db.commit()
        return row.id


async def test_a_scheduled_start_finds_its_topology_gone_and_tells_the_owner_once(
    network, forks, statuses
):
    _the_device_is(network, True)
    network.get(STAYS).mock(return_value=TOPOLOGY_GONE)
    await _due()
    for _ in range(3):
        await expiration._run_expiration_cycle()
    (row,), events = await _rows_and_events()
    assert (row.status, events) == (ReservationStatus.FAILED, ["failed"])
    assert row.ended_at is not None
    assert "RESERVED" not in statuses
    assert forks.call_count == 0


@pytest.mark.parametrize("answer", UNUSABLE)
async def test_a_scheduled_start_waits_while_cabling_does_not_say(network, forks, statuses, answer):
    _the_device_is(network, True)
    forks.respond(201, json={"fork_id": str(uuid.uuid4()), "version_number": 1})
    said = UNUSABLE[answer]
    network.get(STAYS).mock(
        **{"side_effect" if isinstance(said, Exception) else "return_value": said}
    )
    await _due()
    await expiration._run_expiration_cycle()
    (row,), events = await _rows_and_events()
    assert (row.status, events) == (ReservationStatus.PENDING, [])
    assert "RESERVED" not in statuses

    network.get(STAYS).mock(
        return_value=httpx.Response(200, json={"topology_id": TOPOLOGY}), side_effect=None
    )
    await expiration._run_expiration_cycle()
    (row,), events = await _rows_and_events()
    assert (row.status, events) == (ReservationStatus.ACTIVE, ["created", "wiring_changed"])
    assert statuses[-1] == "RESERVED"


async def test_a_start_cancelled_while_cabling_answers_tells_nobody_it_failed(
    network, forks, statuses
):
    async def cancelled_first(_request):
        await _moved_to(ReservationStatus.CANCELLED)
        return TOPOLOGY_GONE

    network.get(STAYS).mock(side_effect=cancelled_first)
    await _due()
    await expiration._run_expiration_cycle()
    (row,), events = await _rows_and_events()
    assert (row.status, events) == (ReservationStatus.CANCELLED, [])


async def test_an_edit_of_a_booking_whose_topology_is_gone_is_judged_by_no_canvas(network, client):
    """As before: a reservation that exists is not refused an edit because there is nothing to
    judge it by."""
    _cabling_answers(network, 404, {"detail": "Topology not found"})
    rid = await _due()
    async with Session() as db:
        later = datetime.now(timezone.utc) + timedelta(days=1)
        await db.execute(
            update(Reservation).values(start_time=later, end_time=later + timedelta(hours=1))
        )
        await db.commit()
    answer = await client.patch(f"/{rid}", json={"device_ids": [DEVICE]})
    assert answer.status_code == 200, answer.text
