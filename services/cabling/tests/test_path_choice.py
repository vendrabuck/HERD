"""Path choice at fork save and activation (ADR 0019 phase 1, BB-PATH-1 to BB-PATH-5).

Graphs here are small: devices `d*` are devices under test, `s*` Layer 2 switches, and
`x` a Layer 1 switch, joined by cables whose port names decide the order among equal
paths. Inventory is stood in for by replacing ``fetch_device_types``.
"""

from __future__ import annotations

import random
import time
import uuid

import pytest
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.connection import Connection
from app.models.fork import ForkConnection, ForkVersion, ReservationFork
from app.models.topology import Topology
from app.schemas.pathfind import PathHop
from app.services import fork_save_service
from app.services.device_types import DeviceTypesUnavailable
from app.services.fork_service import create_fork
from app.services.pathfind_service import choose_path
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

TOKEN = "test-internal-token"
HDR = {"X-Internal-Token": TOKEN}

test_engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(test_engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def setup_db():
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


async def _override_get_db() -> AsyncSession:
    async with TestSessionLocal() as session:
        yield session


@pytest.fixture(autouse=True)
def _token(monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", TOKEN)


@pytest.fixture
async def client():
    app.dependency_overrides[get_db] = _override_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest.fixture
def types(monkeypatch):
    """Device types inventory would answer; a device left out is unknown to it."""
    known: dict[uuid.UUID, str | None] = {}
    calls: list[list[uuid.UUID]] = []

    async def _fetch(device_ids):
        calls.append(list(device_ids))
        return {d: known[d] for d in device_ids if d in known}

    monkeypatch.setattr(fork_save_service, "fetch_device_types", _fetch)
    known_calls = (known, calls)
    return known_calls


async def _cable(da, pa, db_dev, pb, sharing="exclusive") -> uuid.UUID:
    async with TestSessionLocal() as db:
        conn = Connection(
            device_a_id=da,
            port_a=pa,
            device_b_id=db_dev,
            port_b=pb,
            created_by="t",
            sharing=sharing,
        )
        db.add(conn)
        await db.commit()
        return conn.id


async def _other_fork_holding(*ends: tuple[uuid.UUID, str, uuid.UUID, str]) -> uuid.UUID:
    rid = uuid.uuid4()
    async with TestSessionLocal() as db:
        fork = ReservationFork(reservation_id=rid)
        db.add(fork)
        await db.flush()
        db.add(ForkVersion(fork_id=fork.id, version_number=1))
        for da, pa, db_dev, pb in ends:
            db.add(
                ForkConnection(
                    fork_id=fork.id,
                    device_a_id=da,
                    port_a=pa,
                    device_b_id=db_dev,
                    port_b=pb,
                    layer="L1",
                    created_by="t",
                )
            )
        await db.commit()
    return rid


def _canvas(nodes: list[uuid.UUID], edges: list[tuple], edge_ids: list[str] | None = None):
    out_edges = []
    for k, edge in enumerate(edges):
        s, t = edge[0], edge[1]
        item = {
            "id": (edge_ids or [])[k] if edge_ids else f"e{k}",
            "source": f"n{s}",
            "target": f"n{t}",
        }
        if len(edge) > 2:
            item["data"] = edge[2]
        out_edges.append(item)
    return {
        "nodes": [{"id": f"n{i}", "data": {"device": {"id": str(d)}}} for i, d in enumerate(nodes)],
        "edges": out_edges,
    }


async def _new_fork(client) -> uuid.UUID:
    rid = uuid.uuid4()
    resp = await client.post(
        "/internal/forks", json={"reservation_id": str(rid), "member_device_ids": []}, headers=HDR
    )
    assert resp.status_code == 201, resp.text
    return rid


async def _save(client, rid, canvas):
    members = [n["data"]["device"]["id"] for n in canvas["nodes"]]
    return await client.post(
        f"/internal/forks/{rid}/save",
        json={"canvas_data": canvas, "member_device_ids": members},
        headers=HDR,
    )


def _ports(deltas: list[dict]) -> set[frozenset]:
    return {
        frozenset({(d["device_a_id"], d["port_a"]), (d["device_b_id"], d["port_b"])})
        for d in deltas
    }


def _hop(a, pa, b, pb) -> frozenset:
    return frozenset({(str(a), pa), (str(b), pb)})


async def _two_trunks():
    """d1 - s1 = s2 - d2, with trunks t1 (ports t1/t1) and t2 (ports t2/t2)."""
    d1, s1, s2, d2 = (uuid.uuid4() for _ in range(4))
    await _cable(d1, "e0", s1, "p1")
    await _cable(s1, "t1", s2, "t1")
    await _cable(s1, "t2", s2, "t2")
    await _cable(s2, "p1", d2, "e0")
    return d1, s1, s2, d2


# --- BB-PATH-4: one database state, one answer ---


def test_choose_path_picks_the_smallest_port_names_whatever_the_row_order():
    a, m1, m2, b = (uuid.uuid4() for _ in range(4))
    forward = {
        a: [(m1, "z", "in"), (m2, "a", "in")],
        m1: [(a, "in", "z"), (b, "out", "x")],
        m2: [(a, "in", "a"), (b, "out", "y")],
        b: [(m1, "x", "out"), (m2, "y", "out")],
    }
    backward = {k: list(reversed(v)) for k, v in forward.items()}
    expected = [
        PathHop(device_id=a, port_in=None, port_out="a"),
        PathHop(device_id=m2, port_in="in", port_out="out"),
        PathHop(device_id=b, port_in="y", port_out=None),
    ]
    assert choose_path(forward, a, b) == expected
    assert choose_path(backward, a, b) == expected


def test_choose_path_ties_on_ports_fall_to_the_device_id_text():
    a, b = uuid.uuid4(), uuid.uuid4()
    low, high = sorted((uuid.uuid4(), uuid.uuid4()), key=str)
    graph = {
        a: [(high, "p", "p"), (low, "p", "p")],
        high: [(a, "p", "p"), (b, "q", "q")],
        low: [(a, "p", "p"), (b, "q", "q")],
        b: [(high, "q", "q"), (low, "q", "q")],
    }
    assert choose_path(graph, a, b)[1].device_id == low


def test_choose_path_is_shortest_and_honors_ports_and_exclusions():
    a, m, b = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    graph = {
        a: [(b, "direct", "direct"), (m, "via", "in")],
        m: [(a, "in", "via"), (b, "out", "back")],
        b: [(a, "direct", "direct"), (m, "back", "out")],
    }
    assert [h.device_id for h in choose_path(graph, a, b)] == [a, b]
    assert [h.device_id for h in choose_path(graph, a, b, source_port="via")] == [a, m, b]
    assert choose_path(graph, a, b, target_port="nope") is None

    def no_direct(u, lp, v, rp):
        return lp == "direct"

    assert [h.device_id for h in choose_path(graph, a, b, excluded=no_direct)] == [a, m, b]
    assert choose_path(graph, a, uuid.uuid4()) is None
    assert choose_path(graph, a, a) == [PathHop(device_id=a)]


def test_choose_path_never_passes_through_an_end():
    a, b, m = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    # a - b - m - b' is impossible: the only way to b is the direct cable on port "x".
    graph = {
        a: [(b, "x", "x")],
        b: [(a, "x", "x"), (m, "y", "y")],
        m: [(b, "y", "y")],
    }
    assert choose_path(graph, a, b, target_port="y") is None


async def test_save_chooses_the_smaller_port_name_whatever_the_insert_order(client, types):
    d1, s1, s2, d2 = (uuid.uuid4() for _ in range(4))
    await _cable(d1, "e0", s1, "p1")
    await _cable(s1, "t9", s2, "t9")
    await _cable(s1, "t1", s2, "t1")
    await _cable(s2, "p1", d2, "e0")
    resp = await _save(client, await _new_fork(client), _canvas([d1, d2], [(0, 1)]))
    assert resp.status_code == 200, resp.text
    assert _hop(s1, "t1", s2, "t1") in _ports(resp.json()["built"])


# --- BB-PATH-1: around ports other active forks hold ---


async def test_save_goes_around_a_trunk_another_fork_holds(client, types):
    d1, s1, s2, d2 = await _two_trunks()
    await _other_fork_holding((s1, "t1", s2, "t1"))
    resp = await _save(client, await _new_fork(client), _canvas([d1, d2], [(0, 1)]))
    assert resp.status_code == 200, resp.text
    built = _ports(resp.json()["built"])
    assert _hop(s1, "t2", s2, "t2") in built
    assert _hop(s1, "t1", s2, "t1") not in built


async def test_archived_fork_and_shared_trunk_are_not_avoided(client, types):
    d1, s1, s2, d2 = (uuid.uuid4() for _ in range(4))
    await _cable(d1, "e0", s1, "p1")
    await _cable(s1, "t1", s2, "t1", sharing="shared")
    await _cable(s1, "t2", s2, "t2")
    await _cable(s2, "p1", d2, "e0")
    await _other_fork_holding((s1, "t1", s2, "t1"))
    resp = await _save(client, await _new_fork(client), _canvas([d1, d2], [(0, 1)]))
    assert resp.status_code == 200, resp.text
    assert _hop(s1, "t1", s2, "t1") in _ports(resp.json()["built"])


async def test_save_with_every_path_held_is_todays_409(client, types):
    d1, s1, s2, d2 = await _two_trunks()
    other = await _other_fork_holding((s1, "t1", s2, "t1"), (s1, "t2", s2, "t2"))
    resp = await _save(client, await _new_fork(client), _canvas([d1, d2], [(0, 1)]))
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert (
        detail["message"] == "One or more ports are already claimed by another active reservation"
    )
    assert detail["conflicts"] == sorted(
        [
            {"reservation_id": str(other), "device_id": str(s1), "port": "t1"},
            {"reservation_id": str(other), "device_id": str(s2), "port": "t1"},
        ],
        key=lambda c: (c["reservation_id"], c["device_id"], c["port"]),
    )


async def test_activation_goes_around_a_held_trunk(types):
    d1, s1, s2, d2 = await _two_trunks()
    await _other_fork_holding((s1, "t1", s2, "t1"))
    canvas = _canvas([d1, d2], [(0, 1)])
    async with TestSessionLocal() as db:
        topology = Topology(name="t", canvas_data=canvas, created_by=uuid.uuid4())
        db.add(topology)
        await db.commit()
        fork = await create_fork(
            db,
            reservation_id=uuid.uuid4(),
            parent_topology_id=topology.id,
            parent_version_id=None,
            member_device_ids={d1, d2},
        )
        rows = (
            (await db.execute(select(ForkConnection).where(ForkConnection.fork_id == fork.id)))
            .scalars()
            .all()
        )
    ends = {
        frozenset({(str(r.device_a_id), r.port_a), (str(r.device_b_id), r.port_b)}) for r in rows
    }
    assert _hop(s1, "t2", s2, "t2") in ends


async def test_validation_stays_blind_to_claims():
    d1, s1, s2, d2 = await _two_trunks()
    await _other_fork_holding((s1, "t1", s2, "t1"))
    async with TestSessionLocal() as db:
        resolution = await fork_save_service.resolve_canvas_wiring(db, _canvas([d1, d2], [(0, 1)]))
    assert any(spec.port_a == "t1" for spec in resolution.specs)


# --- BB-PATH-2: a wired link keeps its path ---


async def test_resave_keeps_the_present_trunk_when_a_better_named_one_appears(client, types):
    d1, s1, s2, d2 = (uuid.uuid4() for _ in range(4))
    await _cable(d1, "e0", s1, "p1")
    await _cable(s1, "t5", s2, "t5")
    await _cable(s2, "p1", d2, "e0")
    rid = await _new_fork(client)
    first = await _save(client, rid, _canvas([d1, d2], [(0, 1)], ["first-id"]))
    assert _hop(s1, "t5", s2, "t5") in _ports(first.json()["built"])
    await _cable(s1, "t1", s2, "t1")  # fresh choice would now take t1
    again = await _save(client, rid, _canvas([d1, d2], [(0, 1)], ["renamed-id"]))
    assert again.status_code == 200, again.text
    assert again.json()["built"] == [] and again.json()["released"] == []
    assert again.json()["unchanged_count"] == 3


async def test_a_link_whose_cable_is_gone_is_chosen_again(client, types):
    d1, s1, s2, d2 = (uuid.uuid4() for _ in range(4))
    await _cable(d1, "e0", s1, "p1")
    t5 = await _cable(s1, "t5", s2, "t5")
    await _cable(s2, "p1", d2, "e0")
    rid = await _new_fork(client)
    await _save(client, rid, _canvas([d1, d2], [(0, 1)]))
    await _cable(s1, "t7", s2, "t7")
    async with TestSessionLocal() as db:
        await db.execute(delete(Connection).where(Connection.id == t5))
        await db.commit()
    again = await _save(client, rid, _canvas([d1, d2], [(0, 1)]))
    assert _ports(again.json()["built"]) == {_hop(s1, "t7", s2, "t7")}
    assert _ports(again.json()["released"]) == {_hop(s1, "t5", s2, "t5")}


async def test_a_link_with_other_ports_is_a_new_link(client, types):
    d1, s1, s2, d2 = (uuid.uuid4() for _ in range(4))
    await _cable(d1, "e0", s1, "p1")
    await _cable(d1, "e1", s1, "p2")
    await _cable(s1, "t5", s2, "t5")
    await _cable(s2, "p1", d2, "e0")
    rid = await _new_fork(client)
    await _save(client, rid, _canvas([d1, d2], [(0, 1, {"source_port_name": "e0"})]))
    await _cable(s1, "t1", s2, "t1")
    again = await _save(client, rid, _canvas([d1, d2], [(0, 1, {"source_port_name": "e1"})]))
    assert _hop(s1, "t1", s2, "t1") in _ports(again.json()["built"])


async def test_a_new_link_goes_around_a_kept_layer1_cable(client, types):
    known, _calls = types
    d1, d2, d3, d4, x = (uuid.uuid4() for _ in range(5))
    known.update({d1: "Server", d2: "Server", d3: "Server", d4: "Server", x: "Layer 1 Switch"})
    await _cable(d1, "e0", x, "1")
    await _cable(d3, "e0", x, "1b")
    await _cable(x, "9", d2, "e0")  # the one channel both links could take
    await _cable(x, "9b", d4, "e0")
    rid = await _new_fork(client)
    # d1-d2 is wired first; then d3-d2 is drawn too, which needs the x-d2 cable.
    first = await _save(client, rid, _canvas([d1, d2], [(0, 1)]))
    assert first.status_code == 200
    again = await _save(client, rid, _canvas([d1, d2, d3], [(2, 1), (0, 1)]))
    # The kept link d1-d2 stays on the channel; the new link between another pair may
    # not share it and has no other way to d2, so the save is refused before anything
    # is built, the edge named in validation's form (BB-PATH-3).
    assert again.status_code == 409, again.text
    assert again.json()["detail"] == {
        "error": "fork_links_unwireable",
        "message": fork_save_service.LINKS_UNWIREABLE_MESSAGE,
        "invalid_edges": [
            {
                "edge_id": "e0",
                "source_device_id": str(d3),
                "target_device_id": str(d2),
                "layer": None,
                "reason": "layer1_path_taken",
            }
        ],
    }
    async with TestSessionLocal() as db:
        versions = (await db.execute(select(ForkVersion))).scalars().all()
    assert len(versions) == 2  # creation and the first save; the refusal wrote none


# --- BB-PATH-3: no Layer 1 cable shared by two device pairs ---


async def test_two_pairs_never_share_a_layer1_cable(client, types):
    known, calls = types
    d1, d2, d3, d4, x = (uuid.uuid4() for _ in range(5))
    known.update({x: "Layer 1 Switch", d1: None, d2: None, d3: None, d4: None})
    await _cable(d1, "e0", x, "1")
    await _cable(d3, "e0", x, "2")
    await _cable(x, "8", d2, "e0")
    await _cable(x, "9", d2, "e1")
    resp = await _save(client, await _new_fork(client), _canvas([d1, d2, d3], [(0, 1), (2, 1)]))
    assert resp.status_code == 200, resp.text
    built = _ports(resp.json()["built"])
    assert _hop(x, "8", d2, "e0") in built and _hop(x, "9", d2, "e1") in built
    assert calls  # inventory was asked, only because two pairs met on one cable


async def test_two_pairs_may_share_a_trunk_between_layer2_switches(client, types):
    known, _calls = types
    d1, d2, d3, d4, s1, s2 = (uuid.uuid4() for _ in range(6))
    known.update({s1: "Layer 2 Switch", s2: "Layer 2 Switch"})
    await _cable(d1, "e0", s1, "p1")
    await _cable(d3, "e0", s1, "p3")
    await _cable(s1, "t1", s2, "t1")
    await _cable(s1, "t2", s2, "t2")
    await _cable(s2, "p2", d2, "e0")
    await _cable(s2, "p4", d4, "e0")
    resp = await _save(client, await _new_fork(client), _canvas([d1, d2, d3, d4], [(0, 1), (2, 3)]))
    trunks = [hop for hop in _ports(resp.json()["built"]) if (str(s1), "t1") in hop]
    assert len(trunks) == 1
    assert not any((str(s1), "t2") in hop for hop in _ports(resp.json()["built"]))


async def test_same_pair_without_ports_is_still_one_wire_and_asks_nothing(client, types):
    _known, calls = types
    d1, x, d2 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _cable(d1, "e0", x, "1")
    await _cable(x, "2", d2, "e0")
    resp = await _save(client, await _new_fork(client), _canvas([d1, d2], [(0, 1), (1, 0)]))
    assert len(resp.json()["built"]) == 2
    assert calls == []


async def test_inventory_unavailable_when_pairs_meet_is_503(client, monkeypatch):
    async def _down(device_ids):
        raise DeviceTypesUnavailable("ConnectError")

    monkeypatch.setattr(fork_save_service, "fetch_device_types", _down)
    d1, d2, d3, x = (uuid.uuid4() for _ in range(4))
    await _cable(d1, "e0", x, "1")
    await _cable(d3, "e0", x, "2")
    await _cable(x, "8", d2, "e0")
    rid = await _new_fork(client)
    resp = await _save(client, rid, _canvas([d1, d2, d3], [(0, 1), (2, 1)]))
    assert resp.status_code == 503
    assert resp.json()["detail"] == fork_save_service.DEVICE_TYPES_UNAVAILABLE_DETAIL


# --- BB-PATH-5: start again from path choice ---


async def test_port_taken_after_path_choice_restarts_and_goes_around(client, types, monkeypatch):
    d1, s1, s2, d2 = await _two_trunks()
    rid = await _new_fork(client)
    real_lock = fork_save_service.lock_port_claims
    taken: list[uuid.UUID] = []

    async def _another_fork_takes_t1_first(db, to_build):
        if not taken:
            taken.append(await _other_fork_holding((s1, "t1", s2, "t1")))
        await real_lock(db, to_build)

    monkeypatch.setattr(fork_save_service, "lock_port_claims", _another_fork_takes_t1_first)
    resp = await _save(client, rid, _canvas([d1, d2], [(0, 1)]))
    assert resp.status_code == 200, resp.text
    assert _hop(s1, "t2", s2, "t2") in _ports(resp.json()["built"])


async def test_three_lost_races_refuse_409_with_the_conflicts(client, types, monkeypatch):
    """Three trunks; each attempt's choice is taken by another fork before its claim
    check, so the third attempt's 409 is the answer."""
    d1, s1, s2, d2 = await _two_trunks()
    await _cable(s1, "t3", s2, "t3")
    rid = await _new_fork(client)
    real_lock = fork_save_service.lock_port_claims
    attempts: list[int] = []

    async def _every_choice_is_taken(db, to_build):
        attempts.append(1)
        trunk = [
            (s.device_a_id, s.port_a, s.device_b_id, s.port_b)
            for s in to_build
            if {s.device_a_id, s.device_b_id} == {s1, s2}
        ]
        await _other_fork_holding(*trunk)
        await real_lock(db, to_build)

    monkeypatch.setattr(fork_save_service, "lock_port_claims", _every_choice_is_taken)
    resp = await _save(client, rid, _canvas([d1, d2], [(0, 1)]))
    assert len(attempts) == fork_save_service.PATH_CHOICE_ATTEMPTS == 3
    assert resp.status_code == 409
    assert resp.json()["detail"]["message"] == (
        "One or more ports are already claimed by another active reservation"
    )
    async with TestSessionLocal() as db:
        fork = (
            await db.execute(select(ReservationFork).where(ReservationFork.reservation_id == rid))
        ).scalar_one()
        assert (
            await db.execute(select(ForkConnection).where(ForkConnection.fork_id == fork.id))
        ).scalars().all() == []


async def test_own_wiring_changed_after_path_choice_restarts(client, types, monkeypatch):
    d1, s1, s2, d2 = await _two_trunks()
    rid = await _new_fork(client)
    real_load = fork_save_service.load_fork_path_context
    loads: list[int] = []

    async def _stale_first_read(db, fork_id, graph_devices):
        context = await real_load(db, fork_id, graph_devices)
        loads.append(1)
        if len(loads) == 1:
            context.old_identities = frozenset({("stale",)})
        return context

    monkeypatch.setattr(fork_save_service, "load_fork_path_context", _stale_first_read)
    resp = await _save(client, rid, _canvas([d1, d2], [(0, 1)]))
    assert resp.status_code == 200, resp.text
    assert len(loads) == 2


async def test_own_wiring_changing_three_times_refuses_409(client, types, monkeypatch):
    d1, s1, s2, d2 = await _two_trunks()
    rid = await _new_fork(client)
    real_load = fork_save_service.load_fork_path_context

    async def _always_stale(db, fork_id, graph_devices):
        context = await real_load(db, fork_id, graph_devices)
        context.old_identities = frozenset({("stale",)})
        return context

    monkeypatch.setattr(fork_save_service, "load_fork_path_context", _always_stale)
    resp = await _save(client, rid, _canvas([d1, d2], [(0, 1)]))
    assert resp.status_code == 409
    assert resp.json()["detail"] == {
        "error": "fork_wiring_changed",
        "message": fork_save_service.FORK_WIRING_CHANGED_MESSAGE,
    }


async def test_a_port_held_at_choice_time_is_refused_at_once(client, types, monkeypatch):
    """The 409 of BB-PATH-1's fallback names a port path choice already saw held, so
    it is not a lost race: one attempt, no restart."""
    d1, s1, s2, d2 = (uuid.uuid4() for _ in range(4))
    await _cable(d1, "e0", s1, "p1")
    await _cable(s1, "t1", s2, "t1")
    await _cable(s2, "p1", d2, "e0")
    await _other_fork_holding((s1, "t1", s2, "t1"))
    rid = await _new_fork(client)
    real_load = fork_save_service.load_fork_path_context
    loads: list[int] = []

    async def _counting(db, fork_id, graph_devices):
        loads.append(1)
        return await real_load(db, fork_id, graph_devices)

    monkeypatch.setattr(fork_save_service, "load_fork_path_context", _counting)
    resp = await _save(client, rid, _canvas([d1, d2], [(0, 1)]))
    assert resp.status_code == 409
    assert len(loads) == 1


# --- stress: the ADR's graph of 200 switches and 5,000 cables ---


def _big_graph(seed: int = 19):
    rng = random.Random(seed)
    switches = [uuid.UUID(int=rng.getrandbits(128)) for _ in range(200)]
    graph: dict[uuid.UUID, list[tuple[uuid.UUID, str, str]]] = {s: [] for s in switches}
    for index in range(5000):
        a, b = rng.sample(switches, 2)
        graph[a].append((b, f"p{index}a", f"p{index}b"))
        graph[b].append((a, f"p{index}b", f"p{index}a"))
    return switches, graph


def test_path_choice_on_200_switches_and_5000_cables_is_fast():
    switches, graph = _big_graph()
    rng = random.Random(7)
    pairs = [tuple(rng.sample(switches, 2)) for _ in range(100)]
    held = {(s, f"p{i}a") for i, s in enumerate(switches[:50])}

    def excluded(u, lp, v, rp):
        return (u, lp) in held or (v, rp) in held

    started = time.perf_counter()
    for source, target in pairs:
        assert choose_path(graph, source, target, excluded=excluded) is not None
    per_choice = (time.perf_counter() - started) / len(pairs)
    # Measured 1.25 ms a choice on the development host, the same pinned to one core
    # (taskset -c 0); the bound is 40 times that, for a slower runner.
    assert per_choice < 0.05, per_choice
