"""Path choice at fork save and activation (ADR 0019 phase 1, BB-PATH-1 to BB-PATH-5).

Graphs here are small: devices `d*` are devices under test, `s*` Layer 2 switches, and
`x` a Layer 1 switch, joined by cables whose port names decide the order among equal
paths. Inventory is stood in for by replacing ``fetch_device_types``.
"""

from __future__ import annotations

import asyncio
import random
import time
import uuid

import pytest
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.connection import Connection
from app.models.fork import (
    ForkConnection,
    ForkStatus_ARCHIVED,
    ForkVersion,
    ReservationFork,
)
from app.models.topology import Topology
from app.schemas.pathfind import PathHop
from app.services import fork_save_service, fork_service
from app.services.device_types import DeviceTypesUnavailable
from app.services.fork_service import create_fork
from app.services.pathfind_service import (
    build_adjacency_graph,
    choose_path,
    find_all_shortest_paths,
)
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, event, select, update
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


async def test_an_archived_forks_wires_are_not_avoided(client, types):
    """An archived fork's wires are history, not a claim: t1 is still chosen."""
    d1, s1, s2, d2 = await _two_trunks()
    other = await _other_fork_holding((s1, "t1", s2, "t1"))
    async with TestSessionLocal() as db:
        await db.execute(
            update(ReservationFork)
            .where(ReservationFork.reservation_id == other)
            .values(status=ForkStatus_ARCHIVED)
        )
        await db.commit()
    resp = await _save(client, await _new_fork(client), _canvas([d1, d2], [(0, 1)]))
    assert resp.status_code == 200, resp.text
    assert _hop(s1, "t1", s2, "t1") in _ports(resp.json()["built"])


async def test_a_shared_trunk_an_active_fork_uses_is_not_avoided(client, types):
    """The ends of a shared connection are never claimed (BB-SHARE-1): t1 is still
    chosen while an active fork wires across it."""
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
    """Activation places the link around the trunk another fork holds, and the version
    it writes stores the link's path (review m4), so the first save after it keeps the
    link by its stored path rather than by the fallback."""
    d1, s1, s2, d2 = await _two_trunks()
    await _other_fork_holding((s1, "t1", s2, "t1"))
    canvas = _canvas([d1, d2], [(0, 1)])
    rid = uuid.uuid4()
    async with TestSessionLocal() as db:
        topology = Topology(name="t", canvas_data=canvas, created_by=uuid.uuid4())
        db.add(topology)
        await db.commit()
        fork = await create_fork(
            db,
            reservation_id=rid,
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
    stored = await _latest_link_paths(rid)
    assert stored is not None, "the activation version stores no link paths"
    assert [entry["link"] for entry in stored] == [sorted([[str(d1), ""], [str(d2), ""]])]
    assert {_hop(*hop) for hop in stored[0]["hops"]} == ends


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


async def _fork_of(rid) -> uuid.UUID:
    async with TestSessionLocal() as db:
        return (
            await db.execute(
                select(ReservationFork.id).where(ReservationFork.reservation_id == rid)
            )
        ).scalar_one()


async def _wiring(rid) -> set[frozenset]:
    fork_id = await _fork_of(rid)
    async with TestSessionLocal() as db:
        rows = (
            (await db.execute(select(ForkConnection).where(ForkConnection.fork_id == fork_id)))
            .scalars()
            .all()
        )
    return {_hop(r.device_a_id, r.port_a, r.device_b_id, r.port_b) for r in rows}


async def _as_before_0017(rid, *, null_edge_keys: bool = False) -> None:
    """Make the fork look as it did before migration 0017: no version stores link
    paths; with ``null_edge_keys``, its wires carry no edge id either (before 0008)."""
    fork_id = await _fork_of(rid)
    async with TestSessionLocal() as db:
        await db.execute(
            update(ForkVersion).where(ForkVersion.fork_id == fork_id).values(link_paths=None)
        )
        if null_edge_keys:
            await db.execute(
                update(ForkConnection)
                .where(ForkConnection.fork_id == fork_id)
                .values(edge_key=None)
            )
        await db.commit()


async def _latest_link_paths(rid):
    fork_id = await _fork_of(rid)
    async with TestSessionLocal() as db:
        return (
            await db.execute(
                select(ForkVersion.link_paths)
                .where(ForkVersion.fork_id == fork_id)
                .order_by(ForkVersion.version_number.desc())
                .limit(1)
            )
        ).scalar_one()


def _no_change(resp) -> None:
    assert resp.status_code == 200, resp.text
    assert resp.json()["built"] == [], resp.json()["built"]
    assert resp.json()["released"] == [], resp.json()["released"]


async def _rider_canvas_on_t5():
    """d1 - s1 = s2 - d2 over trunk t5 only; link A is d1 to d2 and link B is d1 to s2,
    which rides A's first two hops (recorded once, under A's edge)."""
    d1, s1, s2, d2 = (uuid.uuid4() for _ in range(4))
    await _cable(d1, "e0", s1, "p1")
    await _cable(s1, "t5", s2, "t5")
    await _cable(s2, "p1", d2, "e0")
    return d1, s1, s2, d2, _canvas([d1, d2, s2], [(0, 1), (0, 2)], ["A", "B"])


async def test_a_redrawn_edge_keeps_its_trunk_on_every_later_save(client, types):
    """Review probe 1: the edge is deleted and drawn again under a new id; every
    later save of the same canvas keeps the link on t5 although t1 now sorts first."""
    d1, s1, s2, d2 = (uuid.uuid4() for _ in range(4))
    await _cable(d1, "e0", s1, "p1")
    await _cable(s1, "t5", s2, "t5")
    await _cable(s2, "p1", d2, "e0")
    rid = await _new_fork(client)
    await _save(client, rid, _canvas([d1, d2], [(0, 1)], ["first-id"]))
    wired = await _wiring(rid)
    await _cable(s1, "t1", s2, "t1")
    for edge_id in ("redrawn-id", "redrawn-id", "third-id"):
        _no_change(await _save(client, rid, _canvas([d1, d2], [(0, 1)], [edge_id])))
    assert await _wiring(rid) == wired


async def test_an_edge_with_no_id_keeps_its_trunk(client, types):
    """Review probe 2: wires built from an edge with no id carry no edge id; the link
    still keeps its trunk on every later save."""
    d1, s1, s2, d2 = (uuid.uuid4() for _ in range(4))
    await _cable(d1, "e0", s1, "p1")
    await _cable(s1, "t5", s2, "t5")
    await _cable(s2, "p1", d2, "e0")
    canvas = _canvas([d1, d2], [(0, 1)])
    del canvas["edges"][0]["id"]
    rid = await _new_fork(client)
    first = await _save(client, rid, canvas)
    assert {d["edge_key"] for d in first.json()["built"]} == {None}
    await _cable(s1, "t1", s2, "t1")
    _no_change(await _save(client, rid, canvas))
    _no_change(await _save(client, rid, canvas))
    assert _hop(s1, "t5", s2, "t5") in await _wiring(rid)


async def test_a_link_riding_another_links_hops_keeps_them(client, types):
    """Review probe 3: B rides hops recorded under A; when t1 appears, a re-save keeps
    both links on t5, so the fork never wires two parallel trunks."""
    d1, s1, s2, _d2, canvas = await _rider_canvas_on_t5()
    rid = await _new_fork(client)
    await _save(client, rid, canvas)
    wired = await _wiring(rid)
    await _cable(s1, "t1", s2, "t1")
    _no_change(await _save(client, rid, canvas))
    _no_change(await _save(client, rid, canvas))
    assert await _wiring(rid) == wired


@pytest.mark.parametrize("null_edge_keys", [False, True], ids=["before-0017", "before-0008"])
async def test_first_save_after_the_upgrade_keeps_every_link(client, types, null_edge_keys):
    """A fork whose versions store no link paths (written before 0017), with its wires'
    edge ids or without them (before 0008): the first save after the upgrade keeps
    the link and its rider on t5 though t1 now sorts first, and the version it writes
    stores both links' paths, which the next save keeps."""
    d1, s1, s2, d2, canvas = await _rider_canvas_on_t5()
    rid = await _new_fork(client)
    await _save(client, rid, canvas)
    wired = await _wiring(rid)
    await _as_before_0017(rid, null_edge_keys=null_edge_keys)
    await _cable(s1, "t1", s2, "t1")
    _no_change(await _save(client, rid, canvas))
    stored = await _latest_link_paths(rid)
    assert sorted(entry["link"] for entry in stored) == sorted(
        [
            sorted([[str(d1), ""], [str(d2), ""]]),
            sorted([[str(d1), ""], [str(s2), ""]]),
        ]
    )
    _no_change(await _save(client, rid, canvas))
    assert await _wiring(rid) == wired


async def _fork_as_the_old_code_left_it(canvas: dict, rows: list[tuple]) -> uuid.UUID:
    """A fork as cabling left it before link paths were stored: wires with the given
    edge ids (``(da, pa, db, pb, edge_key)``) and one version with ``canvas`` and no
    link paths. Returns the reservation id."""
    rid = uuid.uuid4()
    async with TestSessionLocal() as db:
        fork = ReservationFork(reservation_id=rid, canvas_data=canvas)
        db.add(fork)
        await db.flush()
        db.add(ForkVersion(fork_id=fork.id, version_number=1, canvas_data=canvas))
        for da, pa, db_dev, pb, edge_key in rows:
            db.add(
                ForkConnection(
                    fork_id=fork.id,
                    device_a_id=da,
                    port_a=pa,
                    device_b_id=db_dev,
                    port_b=pb,
                    layer="L1",
                    edge_key=edge_key,
                    created_by="t",
                )
            )
        await db.commit()
    return rid


async def _upgrade_lab(known):
    """d1 - s1 = s2 - d2 over trunks t5 and t1 (t1 sorts first), with d3 on s1 and d4
    on s2. Returns (d1, s1, s2, d2, d3, d4)."""
    d1, s1, s2, d2, d3, d4 = (uuid.uuid4() for _ in range(6))
    await _cable(d1, "e0", s1, "p1")
    await _cable(s1, "t5", s2, "t5")
    await _cable(s1, "t1", s2, "t1")
    await _cable(s2, "p1", d2, "e0")
    await _cable(d3, "e0", s1, "p3")
    await _cable(s2, "p4", d4, "e0")
    known.update({s1: "Layer 2 Switch", s2: "Layer 2 Switch"})
    return d1, s1, s2, d2, d3, d4


@pytest.mark.parametrize("redrawn", ["X", "Y"])
@pytest.mark.parametrize("y_shape", ["switch-line", "device-line"])
async def test_first_save_after_the_upgrade_keeps_a_line_beside_a_redrawn_one(
    client, types, redrawn, y_shape
):
    """Review U1, probes B and C, and their mirror. Line X (d1 to d2) rides t5, line Y
    rides t1 (as a line s1:t1 to s2:t1, or as d3 to d4), and the fork was saved before
    link paths were stored. One of the two lines was deleted and drawn again under the
    old code, so its wires carry an id the last saved canvas no longer names. The first
    save after the upgrade keeps X on t5 and Y on t1 either way: a wire under a stale id
    costs more than one under the link's own id, and less than one under another named
    line's id."""
    known, _calls = types
    d1, s1, s2, d2, d3, d4 = await _upgrade_lab(known)
    x_id, y_id = ("X-redrawn", "Y") if redrawn == "X" else ("X", "Y-redrawn")
    x_rows = "X-old" if redrawn == "X" else "X"
    y_rows = "Y-old" if redrawn == "Y" else "Y"
    rows = [
        (d1, "e0", s1, "p1", x_rows),
        (s1, "t5", s2, "t5", x_rows),
        (s2, "p1", d2, "e0", x_rows),
        (s1, "t1", s2, "t1", y_rows),
    ]
    if y_shape == "switch-line":
        canvas = _canvas(
            [d1, d2, s1, s2],
            [(0, 1), (2, 3, {"source_port_name": "t1", "target_port_name": "t1"})],
            [x_id, y_id],
        )
    else:
        canvas = _canvas([d1, d2, d3, d4], [(0, 1), (2, 3)], [x_id, y_id])
        rows += [(d3, "e0", s1, "p3", y_rows), (s2, "p4", d4, "e0", y_rows)]
    rid = await _fork_as_the_old_code_left_it(canvas, rows)
    wired = await _wiring(rid)
    _no_change(await _save(client, rid, canvas))
    assert await _wiring(rid) == wired
    _no_change(await _save(client, rid, canvas))


@pytest.mark.parametrize("chosen_end", ["first", "second"])
async def test_first_save_after_the_upgrade_keeps_a_link_on_its_chosen_port(
    client, types, chosen_end
):
    """Review m11: two lines between d1 and d2 through s1, which reaches d2 on two
    cables (s1:p2 to d2:e0 and s1:p3 to d2:e1). Line A chose d2's port e1, line B chose
    none, and the fork was saved before link paths were stored with wires under ids the
    canvas no longer names, so both of A's routes cost the same and p2 sorts first. The
    first save after the upgrade keeps A entering d2 on its chosen e1, with d2 as either
    end of the link (the fallback's source or its target)."""
    low, high = uuid.UUID(int=1), uuid.UUID(int=2)
    d1, d2 = (high, low) if chosen_end == "first" else (low, high)
    s1 = uuid.uuid4()
    await _cable(d1, "e0", s1, "p1")
    await _cable(s1, "p2", d2, "e0")
    await _cable(s1, "p3", d2, "e1")
    canvas = _canvas([d1, d2], [(0, 1, {"target_port_name": "e1"}), (0, 1)], ["A", "B"])
    rows = [
        (d1, "e0", s1, "p1", "A-old"),
        (s1, "p3", d2, "e1", "A-old"),
        (s1, "p2", d2, "e0", "B-old"),
    ]
    rid = await _fork_as_the_old_code_left_it(canvas, rows)
    _no_change(await _save(client, rid, canvas))
    assert _hop(s1, "p3", d2, "e1") in await _wiring(rid)


async def test_a_link_on_a_detour_keeps_it_when_another_link_takes_the_free_trunk(client, types):
    """A is placed on t5 while another fork holds t1; once t1 is free, a new link B
    between another pair takes t1. The fork's wires now hold both trunks, and the next
    save still keeps A on t5: a link's path is the one stored for it, not the
    smallest-named one among its wires."""
    d1, s1, s2, d2 = await _two_trunks()  # trunks t1 and t2
    d3, d4 = uuid.uuid4(), uuid.uuid4()
    await _cable(d3, "e0", s1, "p3")
    await _cable(s2, "p4", d4, "e0")
    await _other_fork_holding((s1, "t1", s2, "t1"))
    rid = await _new_fork(client)
    first = await _save(client, rid, _canvas([d1, d2], [(0, 1)], ["A"]))
    assert _hop(s1, "t2", s2, "t2") in _ports(first.json()["built"])
    async with TestSessionLocal() as db:
        await db.execute(
            delete(ForkConnection).where(ForkConnection.fork_id != await _fork_of(rid))
        )
        await db.commit()
    both = _canvas([d1, d2, d3, d4], [(0, 1), (2, 3)], ["A", "B"])
    second = await _save(client, rid, both)
    assert _hop(s1, "t1", s2, "t1") in _ports(second.json()["built"])
    _no_change(await _save(client, rid, both))
    assert {_hop(s1, "t1", s2, "t1"), _hop(s1, "t2", s2, "t2")} <= await _wiring(rid)


async def test_a_new_link_reuses_its_own_forks_trunk(client, types):
    """The fork's own wires are not held against it: a second pair over the same Layer 2
    switches rides the trunk the fork already wires (t1), not the free t2 beside it."""
    known, _calls = types
    d1, s1, s2, d2 = await _two_trunks()
    known.update({s1: "Layer 2 Switch", s2: "Layer 2 Switch"})
    d3, d4 = uuid.uuid4(), uuid.uuid4()
    await _cable(d3, "e0", s1, "p3")
    await _cable(s2, "p4", d4, "e0")
    rid = await _new_fork(client)
    await _save(client, rid, _canvas([d1, d2], [(0, 1)]))
    resp = await _save(client, rid, _canvas([d1, d2, d3, d4], [(0, 1), (2, 3)]))
    assert resp.status_code == 200, resp.text
    assert _ports(resp.json()["built"]) == {_hop(d3, "e0", s1, "p3"), _hop(s2, "p4", d4, "e0")}


async def test_prune_keeps_the_paths_of_the_links_left(client, types):
    """A device removal stores, on the version it writes, the paths of the links that
    keep both ends and every wire, so the next save keeps them too."""
    d1, s1, s2, d2, canvas = await _rider_canvas_on_t5()
    d5 = uuid.uuid4()
    await _cable(d5, "e0", s1, "p5")
    rid = await _new_fork(client)
    with_d5 = _canvas([d1, d2, s2, d5], [(0, 1), (0, 2), (3, 1)], ["A", "B", "C"])
    await _save(client, rid, with_d5)
    pruned = await client.post(
        f"/internal/forks/{rid}/prune-devices", json={"device_ids": [str(d5)]}, headers=HDR
    )
    assert pruned.status_code == 200, pruned.text
    stored = await _latest_link_paths(rid)
    assert sorted(entry["link"] for entry in stored) == sorted(
        [
            sorted([[str(d1), ""], [str(d2), ""]]),
            sorted([[str(d1), ""], [str(s2), ""]]),
        ]
    )
    await _cable(s1, "t1", s2, "t1")
    _no_change(await _save(client, rid, canvas))


class _Statements:
    """Every SQL statement the test engine runs while the block is open."""

    def __enter__(self):
        self.seen: list[str] = []
        event.listen(test_engine.sync_engine, "before_cursor_execute", self._record)
        return self.seen

    def _record(self, _conn, _cursor, statement, *_args):
        self.seen.append(statement)

    def __exit__(self, *_exc):
        event.remove(test_engine.sync_engine, "before_cursor_execute", self._record)


async def test_fork_reads_leave_the_stored_link_paths_unloaded(client, types):
    """Review question 2: the fork read, the version read, a version restore, and a
    canvas PUT that looks at the latest version answer canvases and summaries, so none
    of their statements selects
    `fork_versions.link_paths`; a save, which keeps links by them, does (the control
    that shows the statements are seen)."""
    d1, s1, s2, d2, canvas = await _rider_canvas_on_t5()
    rid = await _new_fork(client)
    with _Statements() as saving:
        _ = (await _save(client, rid, canvas)).json()
    assert any("link_paths" in sql for sql in saving)
    assert await _latest_link_paths(rid)
    with _Statements() as reading:
        fork = await client.get(f"/internal/forks/{rid}", headers=HDR)
        assert fork.status_code == 200, fork.text
        version_id = fork.json()["versions"][0]["id"]
        one = await client.get(f"/internal/forks/{rid}/versions/{version_id}", headers=HDR)
        assert one.status_code == 200, one.text
        restored = await client.post(
            f"/internal/forks/{rid}/versions/{version_id}/restore", headers=HDR
        )
        assert restored.status_code == 200, restored.text
        async with TestSessionLocal() as db:
            await db.execute(
                update(ReservationFork)
                .where(ReservationFork.reservation_id == rid)
                .values(canvas_data={"nodes": "unreadable"})
            )
            await db.commit()
        # An empty canvas over an unreadable draft reads the latest version first.
        cleared = await client.put(
            f"/internal/forks/{rid}/canvas",
            json={"canvas_data": {"nodes": [], "edges": []}},
            headers=HDR,
        )
        assert cleared.status_code == 200, cleared.text
    assert any("fork_versions" in sql for sql in reading)
    assert not [sql for sql in reading if "link_paths" in sql]


# --- BB-PATH-2, property: re-saving an unchanged canvas never changes a hop ---


class _RandomLab:
    """A small random lab: 2 or 3 switches, each a Layer 2 or a Layer 1 switch, joined
    by 0 to 2 trunks per pair; 4 devices, each cabled to 1 or 2 switches; port names
    drawn at random so that their order is random too."""

    def __init__(self, seed: int, known: dict) -> None:
        self.rng = random.Random(seed)
        self.switches = [
            uuid.UUID(int=self.rng.getrandbits(128)) for _ in range(self.rng.randint(2, 3))
        ]
        self.devices = [uuid.UUID(int=self.rng.getrandbits(128)) for _ in range(4)]
        for switch in self.switches:
            known[switch] = self.rng.choice(["Layer 2 Switch", "Layer 1 Switch"])
        for device in self.devices:
            known[device] = "Server"
        self.ports: dict[uuid.UUID, list[str]] = {}
        self.counter = 0
        self.cables: list[tuple] = []

    def port(self, device, first: str | None = None) -> str:
        self.counter += 1
        name = f"{first or self.rng.choice('bcdefghjk')}{self.counter}"
        self.ports.setdefault(device, []).append(name)
        return name

    async def cable(self, a, b, first: str | None = None) -> None:
        ends = (a, self.port(a, first), b, self.port(b, first))
        await _cable(*ends)
        self.cables.append(ends)

    async def build(self) -> None:
        for i, a in enumerate(self.switches):
            for b in self.switches[i + 1 :]:
                for _ in range(self.rng.randint(0, 2)):
                    await self.cable(a, b)
        for device in self.devices:
            for switch in self.rng.sample(self.switches, self.rng.randint(1, 2)):
                await self.cable(device, switch)

    def canvas(self) -> dict:
        edges = []
        for _ in range(self.rng.randint(1, 4)):
            s, t = self.rng.sample(range(len(self.devices)), 2)
            data = None
            if self.rng.random() < 0.3:
                data = {"source_port_name": self.rng.choice(self.ports[self.devices[s]])}
            edges.append((s, t, data) if data else (s, t))
        return _canvas(self.devices, edges, [f"x{k}" for k in range(len(edges))])

    async def change_something(self, round_number: int, canvas: dict, rid) -> dict:
        """One random change that must move no live link; returns the canvas to save."""
        move = self.rng.choice(["trunk", "hold", "free", "redraw", "reorder", "no-keys"])
        if move == "trunk":
            a, b = self.rng.sample(self.switches, 2)
            await self.cable(a, b, first=f"a{round_number}")  # sorts before every other name
        elif move == "hold":
            await _other_fork_holding(self.rng.choice(self.cables))
        elif move == "free":
            own = await _fork_of(rid)
            async with TestSessionLocal() as db:
                await db.execute(delete(ForkConnection).where(ForkConnection.fork_id != own))
                await db.commit()
        elif move == "redraw":
            canvas = {
                **canvas,
                "edges": [
                    {**e, "id": f"r{round_number}-{k}"} for k, e in enumerate(canvas["edges"])
                ],
            }
        elif move == "reorder":
            edges = list(canvas["edges"])
            self.rng.shuffle(edges)
            canvas = {**canvas, "edges": edges}
        else:
            own = await _fork_of(rid)
            async with TestSessionLocal() as db:
                await db.execute(
                    update(ForkConnection)
                    .where(ForkConnection.fork_id == own)
                    .values(edge_key=None)
                )
                await db.commit()
        return canvas


async def _first_good_save(client, rid, canvas) -> dict:
    """Save, dropping any edge BB-PATH-3 refuses, until the save is accepted."""
    while True:
        resp = await _save(client, rid, canvas)
        if resp.status_code == 200:
            return canvas
        assert resp.status_code == 409, resp.text
        refused = {e["edge_id"] for e in resp.json()["detail"]["invalid_edges"]}
        canvas = {**canvas, "edges": [e for e in canvas["edges"] if e["id"] not in refused]}


@pytest.mark.parametrize("seed", range(40))
async def test_resaving_an_unchanged_canvas_never_changes_a_hop(client, types, seed):
    known, _calls = types
    lab = _RandomLab(seed, known)
    await lab.build()
    rid = await _new_fork(client)
    canvas = await _first_good_save(client, rid, lab.canvas())
    wired = await _wiring(rid)
    for round_number in range(6):
        canvas = await lab.change_something(round_number, canvas, rid)
        _no_change(await _save(client, rid, canvas))
    assert await _wiring(rid) == wired


async def _wire_as_before_the_upgrade(lab: _RandomLab, canvas: dict) -> uuid.UUID:
    """A fork wired the way cabling wired one before path choice existed: each edge in
    canvas order takes the first of ``find_all_shortest_paths`` in database order, a hop
    two edges share is recorded once under the first edge, and the version stores no
    link paths. Returns the reservation id."""
    rid = uuid.uuid4()
    node_device = {n["id"]: uuid.UUID(n["data"]["device"]["id"]) for n in canvas["nodes"]}
    async with TestSessionLocal() as db:
        graph = await build_adjacency_graph(db, device_ids=set(node_device.values()))
        fork = ReservationFork(reservation_id=rid, canvas_data=canvas)
        db.add(fork)
        await db.flush()
        db.add(ForkVersion(fork_id=fork.id, version_number=1, canvas_data=canvas))
        seen: set[tuple] = set()
        for edge in canvas["edges"]:
            data = edge.get("data") or {}
            paths = find_all_shortest_paths(
                graph,
                node_device[edge["source"]],
                node_device[edge["target"]],
                source_port=data.get("source_port_name"),
                target_port=data.get("target_port_name"),
            )
            if not paths:
                continue
            for first, second in zip(paths[0], paths[0][1:]):
                key = fork_save_service.connection_identity(
                    first.device_id, first.port_out, second.device_id, second.port_in, "L1"
                )
                if key in seen:
                    continue
                seen.add(key)
                db.add(
                    ForkConnection(
                        fork_id=fork.id,
                        device_a_id=first.device_id,
                        port_a=first.port_out,
                        device_b_id=second.device_id,
                        port_b=second.port_in,
                        layer="L1",
                        edge_key=edge["id"],
                        created_by="t",
                    )
                )
        await db.commit()
    return rid


@pytest.mark.parametrize("seed", range(40))
async def test_resaving_a_fork_wired_before_the_upgrade_never_changes_a_hop(client, types, seed):
    known, _calls = types
    lab = _RandomLab(seed, known)
    await lab.build()
    canvas = lab.canvas()
    rid = await _wire_as_before_the_upgrade(lab, canvas)
    wired = await _wiring(rid)
    for round_number in range(4):
        if round_number:
            canvas = await lab.change_something(round_number, canvas, rid)
        _no_change(await _save(client, rid, canvas))
    assert await _wiring(rid) == wired
    assert await _latest_link_paths(rid) is not None


# --- M3: a 1,000-link fork ---


async def _thousand_links():
    """1,000 independent links d - s = s' - d', each three cables."""
    cables, nodes, edges = [], [], []
    for k in range(1000):
        d, s, s2, d2 = (uuid.uuid4() for _ in range(4))
        cables += [(d, "e0", s, "p1"), (s, "t5", s2, "t5"), (s2, "p1", d2, "e0")]
        nodes += [d, d2]
        edges.append((2 * k, 2 * k + 1))
    async with TestSessionLocal() as db:
        db.add_all(
            Connection(device_a_id=a, port_a=pa, device_b_id=b, port_b=pb, created_by="t")
            for a, pa, b, pb in cables
        )
        await db.commit()
    return _canvas(nodes, edges)


async def test_a_1000_link_fork_keeps_its_links_in_linear_time(types):
    """The review's shape: 1,000 independent three-cable links. Placing them, keeping
    them from stored paths, and keeping them by the pre-0017 fallback each take well
    under a second, and the event loop is never held for long: a stored path is read in
    time linear in its cables on the loop, the fallback and every choice run in a
    worker thread. The ticker measures the longest stretch the loop could not run."""
    canvas = await _thousand_links()
    devices = {uuid.UUID(n["data"]["device"]["id"]) for n in canvas["nodes"]}
    async with TestSessionLocal() as db:
        graph = await build_adjacency_graph(db, device_ids=devices)

        async def timed(context):
            stretch = 0.0
            done = False

            async def ticker():
                nonlocal stretch
                while not done:
                    started = time.perf_counter()
                    await asyncio.sleep(0.001)
                    stretch = max(stretch, time.perf_counter() - started - 0.001)

            task = asyncio.create_task(ticker())
            await asyncio.sleep(0)
            started = time.perf_counter()
            resolution = await fork_save_service.resolve_canvas_wiring(
                db, canvas, graph=graph, context=context
            )
            elapsed = time.perf_counter() - started
            done = True
            await task
            return resolution, elapsed, stretch

        fork_id = uuid.uuid4()
        placed, place_s, place_stretch = await timed(
            fork_save_service.ForkPathContext(
                fork_id=fork_id, held=frozenset(), old_identities=frozenset()
            )
        )
        assert len(placed.specs) == 3000 and len(placed.link_paths) == 1000
        identities = frozenset(fork_save_service._spec_identity(s) for s in placed.specs)
        kept, kept_s, kept_stretch = await timed(
            fork_save_service.ForkPathContext(
                fork_id=fork_id,
                held=frozenset(),
                old_identities=identities,
                link_paths=placed.link_paths,
            )
        )
        legacy, legacy_s, legacy_stretch = await timed(
            fork_save_service.ForkPathContext(
                fork_id=fork_id,
                held=frozenset(),
                old_identities=identities,
                link_paths=None,
                old_rows=tuple(
                    (s.device_a_id, s.port_a, s.device_b_id, s.port_b, s.edge_key)
                    for s in placed.specs
                ),
                previous_links={
                    key: frozenset({f"e{k}"}) for k, key in enumerate(_identities(canvas))
                },
            )
        )
    assert set(kept.specs) == set(legacy.specs) == set(placed.specs)
    timings = {
        "place": (place_s, place_stretch),
        "kept": (kept_s, kept_stretch),
        "legacy": (legacy_s, legacy_stretch),
    }
    # Measured on the development host pinned to one core (taskset -c 0): place 0.37 s,
    # kept 0.27 s, fallback 0.31 s, the longest event-loop stretch 0.21 s; unpinned
    # 0.16, 0.13, 0.16, and 0.07 s. Before this change keeping the links alone took
    # 6.99 s in one stretch. The bounds leave a slower runner 5 to 13 times the
    # pinned figures and still fail on that.
    assert place_s < 5.0, timings
    assert kept_s < 2.0 and legacy_s < 3.0, timings
    assert max(kept_stretch, legacy_stretch, place_stretch) < 1.0, timings


def _identities(canvas: dict) -> list[tuple]:
    node_device = {n["id"]: uuid.UUID(n["data"]["device"]["id"]) for n in canvas["nodes"]}
    return [
        fork_save_service.link_identity(
            node_device[e["source"]], node_device[e["target"]], None, None
        )
        for e in canvas["edges"]
    ]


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


async def test_a_thousand_links_over_two_switches_ask_inventory_once(types):
    """Review F1: two Layer 2 switches joined by four trunks, 250 devices each cabled to
    one of them, and 1,000 links between random pairs, so pairs meet on nearly every
    cable. Placing them asks inventory once, for every device of the graph (252 ids,
    under the batch bound of 500), not once per link; a second placement on the same
    context asks nothing. Counts calls, reads no clock."""
    known, calls = types
    rng = random.Random(7)
    s1, s2 = uuid.uuid4(), uuid.uuid4()
    duts = [uuid.uuid4() for _ in range(250)]
    known.update({s1: "Layer 2 Switch", s2: "Layer 2 Switch"})
    known.update({d: "Server" for d in duts})
    cables = [(s1, f"t{k}", s2, f"t{k}") for k in range(4)]
    cables += [(d, "e0", s1 if k % 2 else s2, f"p{k}") for k, d in enumerate(duts)]
    async with TestSessionLocal() as db:
        db.add_all(
            Connection(device_a_id=a, port_a=pa, device_b_id=b, port_b=pb, created_by="t")
            for a, pa, b, pb in cables
        )
        await db.commit()
    canvas = _canvas(duts, [tuple(rng.sample(range(250), 2)) for _ in range(1000)])
    context = fork_save_service.ForkPathContext(
        fork_id=uuid.uuid4(), held=frozenset(), old_identities=frozenset()
    )
    async with TestSessionLocal() as db:
        graph = await build_adjacency_graph(db, device_ids=set(duts))
        placed = await fork_save_service.resolve_canvas_wiring(
            db, canvas, graph=graph, context=context
        )
        assert len(placed.link_paths) == len({link for link in _identities(canvas)})
        assert not placed.unwireable_edges
        assert len(calls) == 1, f"{len(calls)} inventory calls"
        assert sorted(calls[0], key=str) == sorted([s1, s2, *duts], key=str)
        await fork_save_service.resolve_canvas_wiring(db, canvas, graph=graph, context=context)
    assert len(calls) == 1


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


# --- BB-PATH-3 reported: validation, the save's refusal, activation ---


async def _one_channel_to_d2(known):
    """d1 and d3 each reach d2 only through x's one channel to d2 (x a Layer 1
    switch); d1 also reaches d4, over a second cable to x and x's channel to d4."""
    d1, d2, d3, d4, x = (uuid.uuid4() for _ in range(5))
    known.update({d1: "Server", d2: "Server", d3: "Server", d4: "Server", x: "Layer 1 Switch"})
    await _cable(d1, "e0", x, "1")
    await _cable(d3, "e0", x, "2")
    await _cable(x, "9", d2, "e0")
    await _cable(x, "8", d4, "e0")
    await _cable(d1, "e1", x, "3")
    return d1, d2, d3, d4, x


async def _topology(canvas) -> uuid.UUID:
    async with TestSessionLocal() as db:
        topology = Topology(name="t", canvas_data=canvas, created_by=uuid.uuid4())
        db.add(topology)
        await db.commit()
        return topology.id


async def test_validation_reports_a_link_layer1_leaves_without_a_path(client, types):
    """In canvas edge order beside the other reasons, in the same form (an edge-pass
    failure on each side of it, so the merge is a sort, review m10); the first link
    over the channel is valid, the second is `layer1_path_taken`."""
    known, _calls = types
    d1, d2, d3, d4, _x = await _one_channel_to_d2(known)
    lone = uuid.uuid4()
    canvas = _canvas(
        [d1, d2, d3, d4, lone],
        [(0, 1, {"layer": "L1"}), (4, 1), (2, 1, {"layer": "L1"}), (0, 3), (4, 3)],
        ["first", "nowhere", "second", "other", "after"],
    )
    resp = await client.post(
        f"/topologies/{await _topology(canvas)}/validate/internal", headers=HDR
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["valid"] is False
    assert body["invalid_edges"] == [
        {
            "edge_id": "nowhere",
            "source_device_id": str(lone),
            "target_device_id": str(d2),
            "layer": None,
            "reason": "no_path",
        },
        {
            "edge_id": "second",
            "source_device_id": str(d3),
            "target_device_id": str(d2),
            "layer": "L1",
            "reason": "layer1_path_taken",
        },
        {
            "edge_id": "after",
            "source_device_id": str(lone),
            "target_device_id": str(d4),
            "layer": None,
            "reason": "no_path",
        },
    ]


async def test_an_unwireable_edge_with_chosen_ports_is_not_called_unconstrained_skip(types):
    """A port-constrained edge that has a path on its ports, which BB-PATH-3 takes away,
    is unwireable, not one of the save's `constrained_edges_skipped` (that list means
    no path on the chosen ports at all)."""
    known, _calls = types
    d1, d2, d3, _d4, _x = await _one_channel_to_d2(known)
    canvas = _canvas([d1, d2, d3], [(0, 1), (2, 1, {"source_port_name": "e0"})], ["a", "b"])
    async with TestSessionLocal() as db:
        resolution = await fork_save_service.resolve_canvas_wiring(
            db, canvas, context=fork_save_service.ForkPathContext.blind()
        )
    assert [edge.edge_id for edge in resolution.unwireable_edges] == ["b"]
    assert resolution.constrained_edges_skipped == ()


async def test_validation_of_layer1_paths_is_blind_to_claims_and_skipped_with_l3_0(client, types):
    """Another fork holding the channel changes nothing in validation; `l3=0` runs no
    BB-PATH-3 placement at all, so asks inventory nothing."""
    known, calls = types
    d1, d2, d3, _d4, x = await _one_channel_to_d2(known)
    await _other_fork_holding((x, "9", d2, "e0"))
    canvas = _canvas([d1, d2, d3], [(0, 1), (2, 1)])
    topology_id = await _topology(canvas)
    full = await client.post(f"/topologies/{topology_id}/validate/internal", headers=HDR)
    assert [e["reason"] for e in full.json()["invalid_edges"]] == ["layer1_path_taken"]
    calls.clear()
    lean = await client.post(
        f"/topologies/{topology_id}/validate/internal", params={"l3": "0"}, headers=HDR
    )
    assert lean.json()["invalid_edges"] == [] and lean.json()["valid"] is True
    assert calls == []


async def test_validation_with_inventory_down_when_pairs_meet_is_503(client, monkeypatch):
    async def _down(device_ids):
        raise DeviceTypesUnavailable("ConnectError")

    monkeypatch.setattr(fork_save_service, "fetch_device_types", _down)
    d1, d2, d3, x = (uuid.uuid4() for _ in range(4))
    await _cable(d1, "e0", x, "1")
    await _cable(d3, "e0", x, "2")
    await _cable(x, "9", d2, "e0")
    canvas = _canvas([d1, d2, d3], [(0, 1), (2, 1)])
    resp = await client.post(
        f"/topologies/{await _topology(canvas)}/validate/internal", headers=HDR
    )
    assert resp.status_code == 503
    assert resp.json()["detail"] == (
        "Could not read device types from inventory to check the wiring paths. Retry the request."
    )


async def test_activation_builds_the_other_links_and_logs_one_warning(types, caplog):
    known, _calls = types
    d1, d2, d3, d4, x = await _one_channel_to_d2(known)
    canvas = _canvas([d1, d2, d3, d4], [(0, 1), (2, 1), (0, 3)], ["first", "second", "other"])
    reservation_id = uuid.uuid4()
    caplog.set_level("WARNING", logger="app.services.fork_service")
    async with TestSessionLocal() as db:
        fork = await create_fork(
            db,
            reservation_id=reservation_id,
            parent_topology_id=await _topology(canvas),
            parent_version_id=None,
            member_device_ids={d1, d2, d3, d4},
        )
        fork_id = fork.id
    assert await _wiring(reservation_id) == {
        _hop(d1, "e0", x, "1"),
        _hop(x, "9", d2, "e0"),
        _hop(d1, "e1", x, "3"),
        _hop(x, "8", d4, "e0"),
    }
    warnings = [r for r in caplog.records if r.getMessage() == "fork_links_unwireable"]
    assert len(warnings) == 1
    assert warnings[0].fork_id == str(fork_id)
    assert warnings[0].reservation_id == str(reservation_id)
    assert warnings[0].edge_ids == ["second"]


@pytest.mark.parametrize("stored", [False, True], ids=["before-0017", "after"])
async def test_a_live_fork_whose_links_already_share_a_channel_keeps_working(client, types, stored):
    """Wired before BB-PATH-3 (both links over x's one channel to d2): every save of
    the same canvas keeps both links and is accepted, nothing built or released."""
    known, _calls = types
    d1, d2, d3, _d4, x = await _one_channel_to_d2(known)
    canvas = _canvas([d1, d2, d3], [(0, 1), (2, 1)], ["first", "second"])
    rid = uuid.uuid4()
    async with TestSessionLocal() as db:
        fork = ReservationFork(reservation_id=rid, canvas_data=canvas)
        db.add(fork)
        await db.flush()
        db.add(ForkVersion(fork_id=fork.id, version_number=1, canvas_data=canvas))
        for da, pa, db_dev, pb, edge_key in [
            (d1, "e0", x, "1", "first"),
            (x, "9", d2, "e0", "first"),
            (d3, "e0", x, "2", "second"),
        ]:
            db.add(
                ForkConnection(
                    fork_id=fork.id,
                    device_a_id=da,
                    port_a=pa,
                    device_b_id=db_dev,
                    port_b=pb,
                    layer="L1",
                    edge_key=edge_key,
                    created_by="t",
                )
            )
        await db.commit()
    wired = await _wiring(rid)
    if stored:
        _no_change(await _save(client, rid, canvas))
        assert await _latest_link_paths(rid) is not None
    _no_change(await _save(client, rid, canvas))
    _no_change(await _save(client, rid, canvas))
    assert await _wiring(rid) == wired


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


async def test_activation_restarts_when_a_port_is_taken_after_path_choice(types, monkeypatch):
    """The activation twin of the save test above: another fork takes t1 between path
    choice and the claim check, so the activation rolls back (freeing its keys) and
    chooses again, going around t1 to t2."""
    d1, s1, s2, d2 = await _two_trunks()
    canvas = _canvas([d1, d2], [(0, 1)])
    real_lock = fork_service.lock_port_claims
    taken: list[uuid.UUID] = []
    events: list[str] = []

    async def _another_fork_takes_t1_first(db, to_build):
        events.append("lock")
        if not taken:
            taken.append(await _other_fork_holding((s1, "t1", s2, "t1")))
        await real_lock(db, to_build)

    monkeypatch.setattr(fork_service, "lock_port_claims", _another_fork_takes_t1_first)
    reservation_id = uuid.uuid4()
    async with TestSessionLocal() as db:
        real_rollback = db.rollback

        async def _rollback():
            events.append("rollback")
            await real_rollback()

        monkeypatch.setattr(db, "rollback", _rollback)
        await create_fork(
            db,
            reservation_id=reservation_id,
            parent_topology_id=await _topology(canvas),
            parent_version_id=None,
            member_device_ids={d1, d2},
        )
    assert events == ["lock", "rollback", "lock"]
    wired = await _wiring(reservation_id)
    assert _hop(s1, "t2", s2, "t2") in wired and _hop(s1, "t1", s2, "t1") not in wired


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
