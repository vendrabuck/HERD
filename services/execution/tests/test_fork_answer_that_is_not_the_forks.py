"""Only cabling's own answer about a fork is read as its wiring (WIRE-ORDER-6, issue #2283).

Every layer's pass releases what the fork's intended set does not hold, so an answer that
does not positively say what the fork holds must release nothing. A reservation that has no
fork is cabling's own 404, `Fork not found`; a missing route, a gateway, or a page answers
404 too and says nothing about the fork. A cabling from before #2283 answers 200 with the
stored keys, under which a line's hops may not pair.

The space: each such answer, times what the event says a save did, over a ledger that holds
a pair, a VLAN membership, and a route pin. In-memory SQLite, the real fork read over an
httpx transport, the driver answered by a recorder.
"""

import uuid
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from app.config import settings
from app.database import Base
from app.models.l1_connection_assignment import L1ConnectionAssignment
from app.models.l2_port_assignment import L2PortAssignment
from app.models.reservation_wiring_state import ReservationWiringState
from app.models.route_assignment import RouteAssignment
from app.models.vlan_assignment import VlanAssignment
from app.services.nats_consumer import handle_reservation_event
from app.services.wiring.upstream import ForkIntent, TransientUpstreamError
from app.services.wiring_retry_service import reattempt_reservation, run_wiring_retry_tick
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests._upstream_stub import StubUpstreamReader, always

pytestmark = pytest.mark.asyncio

engine = create_async_engine(
    "sqlite+aiosqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
Session = async_sessionmaker(engine, expire_on_commit=False)

RES, L1_SWITCH, L2_SWITCH, L3_SWITCH, DUT = (str(uuid.uuid4()) for _ in range(5))
TYPES = {L1_SWITCH: "Layer 1 Switch", L2_SWITCH: "Layer 2 Switch", L3_SWITCH: "Layer 3 Switch"}
MODELS = (L1ConnectionAssignment, L2PortAssignment, RouteAssignment)
ROUTE = {"destination": "10.9.0.0/24", "next_hop": "10.9.0.1"}
HOP = {
    "device_a_id": DUT,
    "port_a": "e0",
    "device_b_id": L1_SWITCH,
    "port_b": "p1",
    "layer": "L1",
    "edge_key": "e1",
}

# The bodies reservations refuses too (`services/reservations/tests/_upstream_bodies.py`).
OTHER_404S = {
    "no such route": {"json": {"detail": "Not Found"}},
    "a version": {"json": {"detail": "Version not found"}},
    "a gateway": {"text": "404 page not found\n"},
    "a page": {"html": "<html><body>Fork not found</body></html>"},
    "a list": {"json": ["Fork not found"]},
    "no detail": {"json": {}},
    "empty": {},
}
ANSWERS = {
    **{name: (404, body) for name, body in OTHER_404S.items()},
    "the detail under 410": (410, {"json": {"detail": "Fork not found"}}),
    "a cabling that does not key by line": (200, {"json": {"connections": [], "l3_routes": []}}),
    "a cabling that says it does not": (
        200,
        {"json": {"connections": [], "l3_routes": [], "wires_keyed_by_line": False}},
    ),
}
# What the event says the save dropped and added.
EVENTS = {"adds": ([], [HOP]), "removes": ([HOP], []), "changes nothing": ([], []), "heal": None}


@pytest.fixture(autouse=True)
async def ledger(monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", "test-token")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


def _sessions():
    return Session()


async def _seed_live():
    """One live row on each layer, applied at version 1."""
    async with Session() as db:
        allocation = VlanAssignment(
            reservation_id=uuid.UUID(RES), fabric_id=uuid.uuid4(), vlan_id=7, status="ACTIVE"
        )
        db.add(allocation)
        await db.flush()
        common = {"reservation_id": uuid.UUID(RES), "status": "ACTIVE"}
        db.add_all(
            [
                L1ConnectionAssignment(
                    switch_device_id=uuid.UUID(L1_SWITCH), port_a="p1", port_b="p2", **common
                ),
                L2PortAssignment(
                    switch_device_id=uuid.UUID(L2_SWITCH),
                    port="q1",
                    vlan_assignment_id=allocation.id,
                    **common,
                ),
                RouteAssignment(device_id=uuid.UUID(L3_SWITCH), routes=[ROUTE], **common),
                ReservationWiringState(
                    reservation_id=uuid.UUID(RES), last_applied_fork_version=1, frozen=False
                ),
            ]
        )
        await db.commit()


async def _statuses() -> list[str]:
    async with Session() as db:
        return [(await db.scalars(select(model))).one().status for model in MODELS]


async def _applied() -> int:
    async with Session() as db:
        return (await db.scalars(select(ReservationWiringState))).one().last_applied_fork_version


async def _device(device_id):
    if device_id not in TYPES:
        return {"id": device_id, "name": "dut", "connection_type": "Server", "field_data": {}}
    return {
        "id": device_id,
        "name": "switch",
        "template_id": "t",
        "driver_id": str(uuid.uuid4()),
        "driver_sha256": "sha",
        "driver_filename": "d.zip",
        "connection_type": TYPES[device_id],
        "field_data": {},
    }


class _Stage:
    """The real fork read answered with `status` and `body`, every other read stubbed, and
    the port and route calls the driver got."""

    def __init__(self, status: int, body: dict):
        self.calls: list[str] = []
        self._client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _request: httpx.Response(status, **body))
        )
        self.reader = StubUpstreamReader(
            devices=_device,
            templates=always({"id": "t", "name": "t", "sections": []}),
            protected_ports=always(frozenset()),
            client=self._client,
        )

    def _drive(self, _path, action, _context, **_kwargs):
        if action not in ("login", "logout"):
            self.calls.append(action)
        return {"success": True, "output": {}, "error": None, "duration_ms": 1}

    async def __aenter__(self):
        self._patches = [
            patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/tmp/d")),
            patch("app.services.driver_sandbox.execute_driver_method", side_effect=self._drive),
            patch(
                "app.services.vlan_service.fetch_fabric_id",
                new=AsyncMock(return_value=uuid.uuid4()),
            ),
        ]
        for p in self._patches:
            p.start()
        return self

    async def __aexit__(self, *_exc):
        for p in self._patches:
            p.stop()
        await self._client.aclose()

    async def save(self, change=([], [])):
        released, built = change or (None, None)
        await handle_reservation_event(
            {
                "event": "reservation.wiring_changed",
                "reservation_id": RES,
                "fork_version": 2,
                "released": released,
                "built": built,
            },
            _sessions,
            reader=self.reader,
        )


@pytest.mark.parametrize("event", EVENTS.values(), ids=EVENTS.keys())
@pytest.mark.parametrize("answer", ANSWERS.values(), ids=ANSWERS.keys())
async def test_an_answer_that_is_not_the_forks_releases_nothing_on_any_layer(answer, event):
    """The event is redelivered: no driver call, every row as it was, no stamp."""
    await _seed_live()
    async with _Stage(*answer) as stage:
        with pytest.raises(TransientUpstreamError):
            await stage.save(event)
    assert stage.calls == []
    assert await _statuses() == ["ACTIVE", "ACTIVE", "ACTIVE"]
    assert await _applied() == 1


async def test_cablings_own_no_fork_still_converges_every_layer_to_empty():
    await _seed_live()
    async with _Stage(404, {"json": {"detail": "Fork not found"}}) as stage:
        await stage.save()
    assert sorted(set(stage.calls)) == ["disconnect_ports", "remove_from_vlan", "remove_route"]
    assert await _statuses() == ["RELEASED", "RELEASED", "RELEASED"]
    assert await _applied() == 2


@pytest.mark.parametrize("channel", ["tick", "manual"])
@pytest.mark.parametrize("answer", ANSWERS.values(), ids=ANSWERS.keys())
async def test_a_retry_neither_builds_nor_parks_on_such_an_answer(answer, channel):
    """The retry channels read the same intent before a build: a failed pair is not driven,
    and is not taken for one the fork no longer asks for."""
    async with Session() as db:
        db.add(
            L1ConnectionAssignment(
                reservation_id=uuid.UUID(RES),
                switch_device_id=uuid.UUID(L1_SWITCH),
                port_a="p1",
                port_b="p2",
                status="FAILED",
                intended="ACTIVE",
                attempts=3,
                last_error="driver timeout",
            )
        )
        await db.commit()
    async with _Stage(*answer) as stage:
        if channel == "tick":
            await run_wiring_retry_tick(_sessions, reader=stage.reader)
        else:
            await reattempt_reservation(RES, _sessions, reader=stage.reader)
    assert stage.calls == []
    async with Session() as db:
        row = (await db.scalars(select(L1ConnectionAssignment))).one()
    assert (row.status, row.intended, row.attempts) == ("FAILED", "ACTIVE", 3)


async def test_an_answer_keyed_by_line_is_read():
    body = {"connections": [HOP], "l3_routes": [], "wires_keyed_by_line": True}
    async with _Stage(200, {"json": body}) as stage:
        intent = await stage.reader.read_fork_intent(RES)
    assert isinstance(intent, ForkIntent)
    assert intent == [HOP]
