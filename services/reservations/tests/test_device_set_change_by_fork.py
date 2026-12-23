"""PATCH /{id} with a changed device set: which canvas judges it (issue #2240,
RES-PATCH-8).

An ACTIVE reservation that has its fork is judged by the fork
(`POST /internal/forks/{id}/validate`); a PENDING one, and an ACTIVE one whose fork does
not exist yet, by the topology it was booked from (`POST /topologies/{id}/validate/internal`).
Every test runs the real route with cabling and inventory answered by respx under httpx,
so what is asserted is which of the two cabling was asked, with what, and what the edit
then did. The topology of every test draws A and B with a line.
"""

import json
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import respx
from app.config import settings
from app.database import Base, engine, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.outbox import OutboxEvent
from app.models.reservation import Reservation, ReservationStatus, TopologyType
from app.routers.reservations import bearer_scheme
from app.services.reservation_service import CABLING_VALIDATION_ANSWER_UNUSABLE
from fastapi.security import HTTPAuthorizationCredentials
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests._upstream_bodies import EVERY_BAD_BODY, answer, objects

Session = async_sessionmaker(engine, expire_on_commit=False)
SVC = "app.services.reservation_service"
INV = settings.inventory_service_url
CAB = settings.cabling_service_url
TOKEN = "internal-token-2240"
OWNER = uuid.uuid4()
A, B, C, D = (str(uuid.UUID(int=n)) for n in (0xA, 0xB, 0xC, 0xD))
TOPOLOGY = uuid.uuid4()

ACTIVE, PENDING = ReservationStatus.ACTIVE, ReservationStatus.PENDING


def _valid(*device_ids) -> httpx.Response:
    return httpx.Response(
        200, json={"valid": True, "invalid_edges": [], "device_ids": list(device_ids)}
    )


def _broken_line(a: str, b: str, *device_ids) -> httpx.Response:
    edge = {
        "edge_id": "e1",
        "source_device_id": a,
        "target_device_id": b,
        "layer": "L1",
        "reason": "no_path",
    }
    return httpx.Response(
        200, json={"valid": False, "invalid_edges": [edge], "device_ids": list(device_ids)}
    )


NO_FORK = httpx.Response(404, json={"detail": "Fork not found"})


@pytest.fixture(autouse=True)
async def setup_db(monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", TOKEN)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    app.dependency_overrides.clear()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


class Peers:
    """The two cabling routes, and the steps after the commit, which other files pin."""

    def __init__(self, router, prune, release):
        self.router, self.prune, self.release = router, prune, release
        self.parent = router.post(f"{CAB}/topologies/{TOPOLOGY}/validate/internal").mock(
            return_value=_valid(A, B)
        )
        self.fork = router.route(method="POST", url__regex=rf"{CAB}/internal/forks/.+/validate")
        self.fork.mock(return_value=_valid(A, B))
        self.session = None

    @property
    def asked(self) -> list[str]:
        """Which canvas each cabling call asked about, in order."""
        return [
            "fork" if "/internal/forks/" in str(call.request.url) else "parent"
            for call in self.router.calls
            if str(call.request.url).startswith(CAB)
        ]


@pytest.fixture
def peers():
    def _devices(request):
        ids = json.loads(request.content)["device_ids"]
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": d,
                        "name": f"dev-{d[-1]}",
                        "topology_type": "PHYSICAL",
                        "status": "AVAILABLE",
                        "exclusive": True,
                    }
                    for d in ids
                ]
            },
        )

    with (
        respx.mock(assert_all_called=False) as router,
        patch(f"{SVC}._prune_removed_devices_from_fork_best_effort", new=AsyncMock()) as prune,
        patch(f"{SVC}._release_exclusive_devices_best_effort", new=AsyncMock()) as release,
        patch(f"{SVC}._hold_added_devices_after_edit", new=AsyncMock()),
    ):
        router.post(f"{INV}/devices/batch").mock(side_effect=_devices)
        yield Peers(router, prune, release)


async def _insert(status, topology_id=TOPOLOGY) -> uuid.UUID:
    now = datetime.now(timezone.utc)
    start = now - timedelta(hours=1) if status == ACTIVE else now + timedelta(days=1)
    async with Session() as s:
        row = Reservation(
            user_id=OWNER,
            owner_name="owner",
            device_ids=[A, B],
            topology_id=topology_id,
            topology_type=TopologyType.PHYSICAL,
            purpose="issue 2240",
            start_time=start,
            end_time=start + timedelta(hours=4),
            status=status,
        )
        s.add(row)
        await s.commit()
        return row.id


async def _patch(rid, device_ids, peers=None) -> httpx.Response:
    async def _get_db():
        async with Session() as session:
            if peers is not None:
                peers.session = session
            yield session

    app.dependency_overrides[get_db] = _get_db
    # An admin on their own reservation: no visibility read.
    app.dependency_overrides[get_current_user_payload] = lambda: {
        "sub": str(OWNER),
        "username": "owner",
        "role": "admin",
    }
    app.dependency_overrides[bearer_scheme] = lambda: HTTPAuthorizationCredentials(
        scheme="Bearer", credentials="caller-jwt"
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        return await ac.patch(f"/{rid}", json={"device_ids": device_ids})


async def _stored(rid):
    async with Session() as s:
        row = await s.get(Reservation, rid)
        events = (await s.execute(select(OutboxEvent.subject))).scalars().all()
        return {str(d) for d in row.device_ids}, row.pending_fork_prune_device_ids, list(events)


async def _assert_unchanged(rid, peers):
    assert await _stored(rid) == ({A, B}, None, [])
    peers.prune.assert_not_awaited()
    peers.release.assert_not_awaited()


# --- taking a device off ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_device_the_topology_names_leaves_an_active_reservation_with_a_fork(peers):
    rid = await _insert(ACTIVE)
    resp = await _patch(rid, [A])
    assert resp.status_code == 200, resp.text
    assert resp.json()["device_ids"] == [A]
    assert peers.asked == ["fork"]
    request = peers.fork.calls.last.request
    assert request.url.path.endswith(f"/internal/forks/{rid}/validate")
    assert request.headers["X-Internal-Token"] == TOKEN
    # The new set: the device being taken off is not in it, so cabling leaves it out.
    assert json.loads(request.content) == {"member_device_ids": [A]}
    assert await _stored(rid) == ({A}, [B], ["herd.reservations.updated"])
    peers.prune.assert_awaited_once_with(rid, [uuid.UUID(B)])
    assert peers.release.await_args.args[:2] == (rid, [uuid.UUID(B)])


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [ACTIVE, PENDING], ids=lambda s: s.value)
async def test_without_a_fork_the_topology_refuses_to_let_a_device_it_names_go(peers, status):
    peers.fork.mock(return_value=NO_FORK)
    rid = await _insert(status)
    resp = await _patch(rid, [A])
    assert resp.status_code == 400
    assert resp.json() == {"detail": {"error": "topology_device_not_member", "device_ids": [B]}}
    # A PENDING reservation has no fork, so cabling is not asked for one.
    assert peers.asked == (["fork", "parent"] if status == ACTIVE else ["parent"])
    await _assert_unchanged(rid, peers)


@pytest.mark.asyncio
async def test_a_broken_line_between_the_devices_kept_does_not_refuse_a_removal(peers):
    peers.fork.mock(return_value=_broken_line(A, B, A, B))
    rid = await _insert(ACTIVE)
    async with Session() as s:
        row = await s.get(Reservation, rid)
        row.device_ids = [A, B, C]
        await s.commit()
    resp = await _patch(rid, [A, B])
    assert resp.status_code == 200, resp.text
    assert await _stored(rid) == ({A, B}, [C], ["herd.reservations.updated"])


# --- adding a device while a line of the topology has no path -----------------------------


@pytest.mark.asyncio
async def test_a_broken_line_of_the_topology_does_not_refuse_an_add_the_fork_accepts(peers):
    peers.parent.mock(return_value=_broken_line(A, B, A, B))
    rid = await _insert(ACTIVE)
    resp = await _patch(rid, [A, B, C])
    assert resp.status_code == 200, resp.text
    assert peers.asked == ["fork"]
    assert await _stored(rid) == ({A, B, C}, None, ["herd.reservations.updated"])


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [ACTIVE, PENDING], ids=lambda s: s.value)
async def test_without_a_fork_a_broken_line_of_the_topology_refuses_an_add(peers, status):
    peers.fork.mock(return_value=NO_FORK)
    peers.parent.mock(return_value=_broken_line(A, B, A, B))
    rid = await _insert(status)
    resp = await _patch(rid, [A, B, C])
    assert resp.status_code == 400
    assert resp.json() == {
        "detail": "Topology has unreachable edges in the cabling graph: e1 (no_path)",
        "unreachable_edges": [{"source_device_id": A, "target_device_id": B, "reason": "no_path"}],
    }
    await _assert_unchanged(rid, peers)


@pytest.mark.asyncio
async def test_a_broken_line_of_the_fork_refuses_an_add(peers):
    peers.fork.mock(return_value=_broken_line(A, B, A, B))
    rid = await _insert(ACTIVE)
    resp = await _patch(rid, [A, B, C])
    assert resp.status_code == 400
    assert resp.json() == {
        "detail": "The reservation's wiring has unreachable edges in the cabling graph: "
        "e1 (no_path)",
        "unreachable_edges": [{"source_device_id": A, "target_device_id": B, "reason": "no_path"}],
        "wiring_of": "reservation",
    }
    assert peers.asked == ["fork"]
    await _assert_unchanged(rid, peers)


@pytest.mark.asyncio
async def test_a_replace_is_judged_as_an_add(peers):
    """D takes the place of C. A and B are kept, so the broken line between them is
    judged and the whole change is refused."""
    peers.fork.mock(return_value=_broken_line(A, B, A, B))
    rid = await _insert(ACTIVE)
    async with Session() as s:
        row = await s.get(Reservation, rid)
        row.device_ids = [A, B, C]
        await s.commit()
    resp = await _patch(rid, [A, B, D])
    assert resp.status_code == 400, resp.text
    assert resp.json()["wiring_of"] == "reservation"
    assert json.loads(peers.fork.calls.last.request.content) == {"member_device_ids": [A, B, D]}
    assert await _stored(rid) == ({A, B, C}, None, [])


# --- a fork that cannot be read --------------------------------------------------------

BAD_ANSWERS = {
    **EVERY_BAD_BODY,
    **objects({}, {"valid": "yes"}, {"valid": True, "device_ids": "ab"}),
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status_code, new_set",
    [(code, ids) for code in (403, 422, 500, 503) for ids in ([A], [A, B, C])]
    + [(409, [A, B, C]), (409, [A, C])],
)
async def test_an_error_status_for_the_fork_is_503_and_changes_nothing(peers, status_code, new_set):
    peers.fork.mock(return_value=httpx.Response(status_code, json={"detail": "cabling's words"}))
    rid = await _insert(ACTIVE)
    resp = await _patch(rid, new_set)
    assert (resp.status_code, resp.json()) == (
        503,
        {"detail": f"Cabling validation returned {status_code}"},
    )
    assert peers.asked == ["fork"]
    await _assert_unchanged(rid, peers)


@pytest.mark.asyncio
async def test_a_saved_canvas_that_cannot_be_read_does_not_refuse_a_removal(peers):
    """Cabling's 409: there is a fork, and an edit that adds nothing asks no more. The
    prune copes with such a canvas (TOPO-PRUNE-1)."""
    peers.fork.mock(return_value=httpx.Response(409, json={"detail": "cabling's words"}))
    rid = await _insert(ACTIVE)
    resp = await _patch(rid, [A])
    assert resp.status_code == 200, resp.text
    assert peers.asked == ["fork"]
    assert await _stored(rid) == ({A}, [B], ["herd.reservations.updated"])


OTHER_404S = {
    "no such route": {"json": {"detail": "Not Found"}},
    "a version": {"json": {"detail": "Version not found"}},
    "a gateway": {"text": "404 page not found\n"},
    "a page": {"html": "<html><body>Fork not found</body></html>"},
    "a list": {"json": ["Fork not found"]},
    "empty": {},
}


@pytest.mark.asyncio
@pytest.mark.parametrize("new_set", [[A], [A, B, C]], ids=["remove", "add"])
@pytest.mark.parametrize("body", OTHER_404S.values(), ids=OTHER_404S.keys())
async def test_only_cablings_own_404_means_no_fork(peers, body, new_set):
    """Read as "no fork", each would send the edit to the topology: a removal refused for
    a device the topology draws, an add judged by the wrong canvas or by none."""
    peers.fork.mock(return_value=httpx.Response(404, **body))
    rid = await _insert(ACTIVE)
    resp = await _patch(rid, new_set)
    assert (resp.status_code, resp.json()) == (
        503,
        {"detail": "Cabling validation returned 404"},
    )
    assert peers.asked == ["fork"]
    await _assert_unchanged(rid, peers)


@pytest.mark.asyncio
async def test_a_fork_read_that_never_arrives_is_503_and_changes_nothing(peers):
    peers.fork.mock(side_effect=httpx.ConnectError("refused"))
    rid = await _insert(ACTIVE)
    resp = await _patch(rid, [A])
    assert (resp.status_code, resp.json()) == (
        503,
        {"detail": "Failed to contact cabling service: ConnectError"},
    )
    assert peers.asked == ["fork"]
    await _assert_unchanged(rid, peers)


@pytest.mark.asyncio
@pytest.mark.parametrize("body", BAD_ANSWERS.values(), ids=BAD_ANSWERS.keys())
async def test_a_fork_answer_that_cannot_be_used_is_503_and_changes_nothing(peers, body):
    peers.fork.mock(return_value=answer(200, body))
    rid = await _insert(ACTIVE)
    resp = await _patch(rid, [A])
    assert (resp.status_code, resp.json()) == (503, {"detail": CABLING_VALIDATION_ANSWER_UNUSABLE})
    assert peers.asked == ["fork"]
    await _assert_unchanged(rid, peers)


@pytest.mark.asyncio
async def test_no_internal_token_is_503_and_asks_neither_canvas(peers, monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", "")
    rid = await _insert(ACTIVE)
    resp = await _patch(rid, [A])
    assert resp.status_code == 503
    assert peers.asked == []
    await _assert_unchanged(rid, peers)


@pytest.mark.asyncio
async def test_no_database_connection_is_held_while_the_fork_is_read(peers):
    held = []

    def _answer(_request):
        held.append(peers.session.in_transaction())
        return _valid(A)

    peers.fork.mock(side_effect=_answer)
    rid = await _insert(ACTIVE)
    resp = await _patch(rid, [A], peers)
    assert resp.status_code == 200, resp.text
    assert held == [False]


# --- when no canvas is asked ------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "topology_id, new_set", [(None, [A]), (TOPOLOGY, [B, A])], ids=["no_topology", "same_set"]
)
async def test_no_canvas_is_asked_without_a_topology_or_a_change(peers, topology_id, new_set):
    rid = await _insert(ACTIVE, topology_id)
    resp = await _patch(rid, new_set)
    assert resp.status_code == 200, resp.text
    assert peers.asked == []
