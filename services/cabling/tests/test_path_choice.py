"""Path choice at fork save and activation (ADR 0019 phase 1, BB-PATH-1 to BB-PATH-5).

Graphs here are small: devices `d*` are devices under test, `s*` Layer 2 switches, and
`x` a Layer 1 switch, joined by cables whose port names decide the order among equal
paths. Inventory is stood in for by replacing ``fetch_device_types``.
"""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import importlib.util
import random
import sys
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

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

# `growth_ratios`, the cost-test rule of `services/common/tests/_cost.py`, loaded by its
# path: this suite's own `tests` package shadows common's, so it cannot be imported by name.
_COST_PATH = Path(__file__).resolve().parents[2] / "common" / "tests" / "_cost.py"
_COST_SPEC = importlib.util.spec_from_file_location("herd_common_tests_cost", _COST_PATH)
_cost = importlib.util.module_from_spec(_COST_SPEC)
sys.modules[_COST_SPEC.name] = _cost  # its dataclasses look their module up by name
_COST_SPEC.loader.exec_module(_cost)
growth_ratios = _cost.growth_ratios
call_profile = _cost.call_profile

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
    """Review probe 2: wires built from an edge with no id carry one key made from the
    line; the link still keeps its trunk on every later save."""
    d1, s1, s2, d2 = (uuid.uuid4() for _ in range(4))
    await _cable(d1, "e0", s1, "p1")
    await _cable(s1, "t5", s2, "t5")
    await _cable(s2, "p1", d2, "e0")
    canvas = _canvas([d1, d2], [(0, 1)])
    del canvas["edges"][0]["id"]
    rid = await _new_fork(client)
    first = await _save(client, rid, canvas)
    (made,) = {d["edge_key"] for d in first.json()["built"]}
    assert made.startswith("line:")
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
    """Review question 2: the version read, a version restore, and a canvas PUT that
    looks at the latest version answer canvases and summaries, so none of their
    statements selects `fork_versions.link_paths`. The fork read, which names each wire's
    line by them (TOPO-FORK-27), selects one version's, however many there are, and a
    save, which keeps links by them, selects them too (the controls that show the
    statements are seen)."""
    d1, s1, s2, d2, canvas = await _rider_canvas_on_t5()
    rid = await _new_fork(client)
    with _Statements() as saving:
        _ = (await _save(client, rid, canvas)).json()
    assert any("link_paths" in sql for sql in saving)
    assert await _latest_link_paths(rid)
    await _save(client, rid, canvas)
    with _Statements() as fork_read:
        fork = await client.get(f"/internal/forks/{rid}", headers=HDR)
    assert fork.status_code == 200, fork.text
    assert len(fork.json()["versions"]) == 3
    (of_the_latest,) = [sql for sql in fork_read if "link_paths" in sql]
    assert "WHERE fork_versions.id = ?" in of_the_latest
    assert "canvas_data" not in of_the_latest
    version_id = fork.json()["versions"][0]["id"]
    with _Statements() as reading:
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
#
# None of these tests bounds a duration in seconds (issue #2133). The test they replace
# bounded the event loop's longest stretch at 1.0 s and the "kept" phase at 2.0 s; a
# stored path is read on the loop by design, so that phase's stretch is nearly the whole
# phase, and a CI runner on which keeping took between 1.0 and 2.0 s failed the stretch
# bound with the product unchanged. What runs off the loop is now judged by which thread
# ran it and by heartbeats of the loop, linear time by how CPU time, and a count of the
# work, grow with the number of links, and a constant-factor slowdown by that count per
# link against a stored figure.

# The bound per fourfold step of `growth_ratios` (`_cost.py`): linear work measures about
# 4, a dominant quadratic about 16.
GROWTH_BOUND = 8.0
# The same step for the counted work, which no clock enters: 3.94 to 4.02 measured, and it
# moves only with the order of the random device ids.
STEPS_BOUND = 4.2
# The counted work per link at 256 links, and how far over it a run may be. Growth cannot
# see work that became some number of times slower for every link; this can. The figures
# are Python 3.12's, the version CI runs: 60 random labs on each of 3.12.3 and 3.12.12
# stayed within 0.5 percent of them, 3.13.12 counts up to 1.2 percent less, and 3.14.0 and
# 3.14.3 up to 7.3 percent more. With the margin of 15 percent a phase fails when a part
# of it that is a tenth or more of its steps is done three times.
# To measure them again, set STEPS_MARGIN to 0 and run
# test_a_fork_of_four_times_the_links_takes_four_times_the_steps on Python 3.12: each phase
# fails and prints its steps per link. A change that is meant to do more work per link and
# fails here updates the figure in the same commit and says why; one that does much less
# work lowers it, or a later slowdown hides in the room it left.
# Issue #2283 raised all four by about 100: the resolver reads each line's key once (87), and
# classifies each edge a second time to count the attachments (16).
STEPS_PER_LINK = {"place": 888, "kept": 581, "legacy": 912, "legacy_foreign": 912}
STEPS_MARGIN = 1.15
# Heartbeats of the loop (one per 1 ms sleep) that must land while the choices of 1,000
# links run, and while the pre-0017 fallback runs on them. 0 means the work ran on the
# loop thread, or on another thread while the loop waited for it; at most 1 that its
# thread kept the interpreter. A free loop beats about once each time the interpreter
# switches threads, which the test makes every 0.5 ms (`SWITCH_INTERVAL`, the default is
# 5 ms). A slower host runs the work longer, so it beats more often, not less.
MIN_BEATS = 2
SWITCH_INTERVAL = 0.0005


@dataclass(frozen=True)
class _Lab:
    """``size`` independent links d - s = s' - d', each three cables: the rows of
    ``connections`` as path choice reads them (id, device a, port a, device b, port b),
    the adjacency graph ``build_adjacency_graph`` makes of them, and a canvas with one
    edge from each d to its d'."""

    size: int
    rows: list[tuple]
    graph: dict[uuid.UUID, list[tuple[uuid.UUID, str, str]]]
    canvas: dict


def _lab(size: int) -> _Lab:
    rows, nodes, edges = [], [], []
    graph: dict[uuid.UUID, list[tuple[uuid.UUID, str, str]]] = {}
    for k in range(size):
        d, s, s2, d2 = (uuid.uuid4() for _ in range(4))
        for a, pa, b, pb in ((d, "e0", s, "p1"), (s, "t5", s2, "t5"), (s2, "p1", d2, "e0")):
            rows.append((uuid.uuid4(), a, pa, b, pb))
            graph.setdefault(a, []).append((b, pa, pb))
            graph.setdefault(b, []).append((a, pb, pa))
        nodes += [d, d2]
        edges.append((2 * k, 2 * k + 1))
    return _Lab(size=size, rows=rows, graph=graph, canvas=_canvas(nodes, edges))


def _place_context() -> fork_save_service.ForkPathContext:
    """A fork that places every link: nothing held, nothing wired yet."""
    return fork_save_service.ForkPathContext(
        fork_id=uuid.uuid4(), held=frozenset(), old_identities=frozenset()
    )


def _keep_context(lab: _Lab, placed, phase: str) -> fork_save_service.ForkPathContext:
    """The same fork saved again: ``kept`` keeps its links from the paths ``placed``
    stored, ``legacy`` by the pre-0017 fallback from the wiring ``placed`` wrote, each
    row with its edge id. ``legacy_foreign`` is ``legacy`` with each link's rows recorded
    under the next link's edge id, so the fallback looks every row's id up among the ids
    all links name; the ids are ``_CountedId``, so a scan for one is counted."""
    context = fork_save_service.ForkPathContext(
        fork_id=uuid.uuid4(),
        held=frozenset(),
        old_identities=frozenset(fork_save_service._spec_identity(s) for s in placed.specs),
        link_paths=placed.link_paths,
    )
    if phase == "kept":
        return context
    id_type, step = {"legacy": (str, 0), "legacy_foreign": (_CountedId, 1)}[phase]
    ids = [id_type(f"e{k}") for k in range(lab.size)]
    recorded = {f"e{k}": ids[(k + step) % lab.size] for k in range(lab.size)}
    return dataclasses.replace(
        context,
        link_paths=None,
        old_rows=tuple(
            (s.device_a_id, s.port_a, s.device_b_id, s.port_b, recorded[s.edge_key])
            for s in placed.specs
        ),
        previous_links={key: frozenset({ids[k]}) for k, key in enumerate(_identities(lab.canvas))},
    )


class _CountedId(str):
    """An edge id whose ``==`` runs in Python, so ``call_profile`` counts each comparison
    a scan of ids makes. A set finds the id by its hash and identity and compares none."""

    __hash__ = str.__hash__

    def __eq__(self, other: object) -> bool:
        return str.__eq__(self, other)


def _as_loaded(context: fork_save_service.ForkPathContext) -> fork_save_service.ForkPathContext:
    """The context as a save loads it: a new object with nothing cached on it. Every save
    loads its own, so work done once per context is paid by every save; a cost run that
    reused one would pay it in its first round only and keep a later, faster round."""
    return dataclasses.replace(context, device_types={}, layer1_cables=set())


class _ConnectionsRead:
    """The session of a cost run: answers ``resolve_canvas_wiring``'s one read, the
    connections around the canvas's devices, with the lab's rows, so the run times path
    choice and not SQLite. ``reads`` counts the reads."""

    def __init__(self, rows: list[tuple]) -> None:
        self.rows = rows
        self.reads = 0

    async def execute(self, _statement):
        self.reads += 1
        return self

    def all(self) -> list[tuple]:
        return self.rows


async def test_a_1000_link_fork_chooses_and_falls_back_off_the_event_loop(types, monkeypatch):
    """1,000 independent three-cable links, read from the database. Placing them chooses
    each link's path once, in a worker thread; keeping them from the stored paths (read
    on the event loop) chooses nothing; keeping them by the pre-0017 fallback runs the
    fallback once, in a worker thread. At least ``MIN_BEATS`` heartbeats of the loop land
    while the choices are made, and while the fallback runs. Judged by which thread ran
    each computation and by those heartbeats, never by a duration (issue #2133)."""
    lab = _lab(1000)
    async with TestSessionLocal() as db:
        db.add_all(
            Connection(id=cid, device_a_id=a, port_a=pa, device_b_id=b, port_b=pb, created_by="t")
            for cid, a, pa, b, pb in lab.rows
        )
        await db.commit()
    devices = {uuid.UUID(n["data"]["device"]["id"]) for n in lab.canvas["nodes"]}

    loop_thread = threading.get_ident()
    beats = 0
    runs: list[tuple[str, bool, int, int]] = []  # name, on the loop, beats before, after

    def watched(name, compute):
        def run(*args, **kwargs):
            before = beats
            try:
                return compute(*args, **kwargs)
            finally:
                runs.append((name, threading.get_ident() == loop_thread, before, beats))

        return run

    monkeypatch.setattr(fork_save_service, "choose_path", watched("choice", choose_path))
    monkeypatch.setattr(
        fork_save_service.ForkPathContext,
        "legacy_kept_paths",
        watched("fallback", fork_save_service.ForkPathContext.legacy_kept_paths),
    )
    stop = asyncio.Event()

    async def heartbeat():
        nonlocal beats
        while not stop.is_set():
            await asyncio.sleep(0.001)
            beats += 1

    async def phase(db, graph, context):
        runs.clear()
        resolution = await fork_save_service.resolve_canvas_wiring(
            db, lab.canvas, graph=graph, context=context
        )
        return resolution, list(runs)

    ticker = asyncio.create_task(heartbeat())
    switch_interval = sys.getswitchinterval()
    sys.setswitchinterval(SWITCH_INTERVAL)
    try:
        async with TestSessionLocal() as db:
            graph = await build_adjacency_graph(db, device_ids=devices)
            placed, place_runs = await phase(db, graph, _place_context())
            kept, kept_runs = await phase(db, graph, _keep_context(lab, placed, "kept"))
            legacy, legacy_runs = await phase(db, graph, _keep_context(lab, placed, "legacy"))
    finally:
        sys.setswitchinterval(switch_interval)
        stop.set()
        await ticker

    # The cost test below builds the same lab without a database; this is the graph the
    # database gives for it.
    assert {d: sorted(n) for d, n in graph.items()} == {d: sorted(n) for d, n in lab.graph.items()}
    assert len(placed.specs) == 3000 and len(placed.link_paths) == 1000
    assert set(kept.specs) == set(legacy.specs) == set(placed.specs)

    def where(phase_runs):
        return Counter((name, "loop" if on_loop else "worker") for name, on_loop, *_ in phase_runs)

    def beats_during(phase_runs):
        """Beats from the start of the first computation to the end of the last."""
        return phase_runs[-1][3] - phase_runs[0][2]

    assert where(place_runs) == {("choice", "worker"): 1000}, where(place_runs)
    place_beats, legacy_beats = beats_during(place_runs), beats_during(legacy_runs)
    assert place_beats >= MIN_BEATS
    assert kept_runs == [], where(kept_runs)
    assert where(legacy_runs) == {("fallback", "worker"): 1}, where(legacy_runs)
    assert legacy_beats >= MIN_BEATS


async def _resolve(lab: _Lab, session: _ConnectionsRead, context):
    return await fork_save_service.resolve_canvas_wiring(
        session, lab.canvas, graph=lab.graph, context=context
    )


@pytest.fixture(scope="module")
def labs() -> Callable[[int, str], tuple[_Lab, fork_save_service.ForkPathContext]]:
    """``labs(size, phase)``: the lab of that size and the context of one phase on it.
    Each lab, and its placement that the keeping phases start from, is built once for all
    the cost tests of this module, which only read them; the context is new each time."""
    lab_of = functools.cache(_lab)

    @functools.cache
    def placed(size: int):
        lab = lab_of(size)
        return asyncio.run(_resolve(lab, _ConnectionsRead(lab.rows), _place_context()))

    def lab_and_context(size: int, phase: str):
        lab = lab_of(size)
        if phase == "place":
            return lab, _place_context()
        return lab, _keep_context(lab, placed(size), phase)

    return lab_and_context


@pytest.fixture
def choices(monkeypatch) -> list[int]:
    """One entry per path choice made. A cost run checks it: all of its links when
    placing, none when keeping, so a keep that silently chose again is not measured as a
    keep."""
    made: list[int] = []

    def counted(*args, **kwargs):
        made.append(1)
        return choose_path(*args, **kwargs)

    monkeypatch.setattr(fork_save_service, "choose_path", counted)
    return made


@pytest.mark.parametrize("phase", ["place", "kept", "legacy"])
def test_a_1000_link_fork_keeps_its_links_in_linear_time(types, choices, labs, phase):
    """Placing a fork's links, keeping them from the stored paths, and keeping them by
    the pre-0017 fallback each cost CPU time linear in the number of links: at n, 4n, and
    16n links (n at least 64, so 16n at least 1,024) the cost grows by at most
    ``GROWTH_BOUND`` per fourfold step (``growth_ratios``: CPU time, fastest of three
    rounds, each with a new context, measured again before a bound fails). Before ADR
    0019 phase 1's change, keeping 1,000 links took 6.99 s in one stretch. Fails a
    quadratic once its part at 16n costs more than twice the linear part; the two tests
    below fail a cheaper one where the links are kept: in the stored-path read, or running
    Python per item. The count also fails a slowdown by a constant factor, which growth
    cannot see."""
    loop = asyncio.new_event_loop()

    def make(size: int):
        lab, context = labs(size, phase)
        return lab, _ConnectionsRead(lab.rows), context

    def run(value) -> None:
        lab, session, context = value
        choices.clear()
        reads = session.reads
        resolution = loop.run_until_complete(_resolve(lab, session, _as_loaded(context)))
        assert len(resolution.specs) == 3 * lab.size, phase
        assert len(resolution.link_paths) == lab.size, phase
        assert len(choices) == (lab.size if phase == "place" else 0), (phase, len(choices))
        assert session.reads == reads + 1, phase

    try:
        n, times, ratios = growth_ratios(make, run, bound=GROWTH_BOUND, start=64)
    finally:
        loop.run_until_complete(loop.shutdown_default_executor())
        loop.close()
    assert max(ratios) <= GROWTH_BOUND, (phase, n, times, ratios)


def test_reading_the_stored_paths_takes_linear_time(types, labs, monkeypatch):
    """The part of keeping that runs on the event loop, timed alone: every
    ``recorded_path`` call one keep makes, made again. Beside the rest of the keep a
    lookup that works through strings inside C (the fork's identities copied for each
    link) can stay under ``GROWTH_BOUND`` at these sizes, and the count below does not
    see it. It starts at 128 links, not 64: in three runs from 64 that copy
    measured 7.2 to 7.9, under the bound, and in four from 128 about 21."""
    read = fork_save_service.ForkPathContext.recorded_path

    def make(size: int) -> list[tuple]:
        lab, context = labs(size, "kept")
        calls: list[tuple] = []

        def recorded(*args):
            calls.append(args)
            return read(*args)

        with monkeypatch.context() as patched:
            patched.setattr(fork_save_service.ForkPathContext, "recorded_path", recorded)
            asyncio.run(_resolve(lab, _ConnectionsRead(lab.rows), context))
        assert len(calls) == size
        return calls

    def run(calls: list[tuple]) -> None:
        context = _as_loaded(calls[0][0])
        paths = [read(context, info, phys_index) for _, info, phys_index in calls]
        assert None not in paths

    n, times, ratios = growth_ratios(
        make, run, bound=GROWTH_BOUND, start=128, min_base_seconds=0.0005
    )
    assert max(ratios) <= GROWTH_BOUND, (n, times, ratios)


class _RunToItsEnd:
    """An async function and its arguments in the shape ``call_profile`` profiles: a call
    runs the coroutine to its end with one ``send`` and no event loop, so nothing it
    awaits may suspend. An await that does fails the test and says so here, or raises
    asyncio's own ``no running event loop``: the code then needs a stand-in, as
    ``to_thread`` has."""

    def __init__(self, function, *args, **kwargs) -> None:
        self.__code__ = function.__code__
        self.__qualname__ = function.__qualname__
        self._start = lambda: function(*args, **kwargs)

    def __call__(self) -> None:
        coroutine = self._start()
        try:
            coroutine.send(None)
        except StopIteration:
            return
        finally:
            coroutine.close()
        pytest.fail(f"{self.__qualname__} suspended at an await; this count runs it in one step")


@pytest.mark.parametrize("phase", sorted(STEPS_PER_LINK))
def test_a_fork_of_four_times_the_links_takes_four_times_the_steps(
    types, choices, labs, monkeypatch, phase
):
    """The same phases counted, with no clock (``call_profile``): the Python steps and
    calls of ``app.services`` and every Python function started outside it, a
    ``UUID.__eq__`` a list membership test runs included. ``legacy_foreign`` is the
    fallback on wires recorded under another link's edge id, which it looks up among the
    ids all links name; on ``legacy``'s wires it never does.

    From 64 links to 256 the count grows by at most ``STEPS_BOUND``, which fails a
    quadratic once its part at 64 links is more than about 2 percent of the linear part (7
    percent at 256), which CPU time cannot see. At 256 links the count per link is at most
    ``STEPS_MARGIN`` times the stored ``STEPS_PER_LINK``, which fails a slowdown by a
    constant factor. A slow or busy host changes neither number.

    Not seen: work that runs no Python per item (a scan of strings, a longer copy) and
    slower work inside one C call. The worker thread's work runs in this thread here, since
    ``call_profile`` counts one thread; the first test proves which thread runs it."""

    async def in_this_thread(function, /, *args, **kwargs):
        return function(*args, **kwargs)

    def steps(size: int) -> int:
        lab, context = labs(size, phase)
        choices.clear()
        with monkeypatch.context() as patched:
            patched.setattr(fork_save_service.asyncio, "to_thread", in_this_thread)
            profile = call_profile(
                _RunToItsEnd(
                    fork_save_service.resolve_canvas_wiring,
                    _ConnectionsRead(lab.rows),
                    lab.canvas,
                    graph=lab.graph,
                    context=context,
                )
            )
        assert len(choices) == (size if phase == "place" else 0), (phase, len(choices))
        return profile.steps + profile.call_events + len(profile.outside_starts)

    small, large = steps(64), steps(256)
    assert large <= STEPS_BOUND * small, (phase, small, large, large / small)
    per_link = large / 256
    assert per_link <= STEPS_MARGIN * STEPS_PER_LINK[phase], (phase, per_link)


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
    assert resp.json()["detail"] == {
        "error": "device_types_unavailable",
        "message": fork_save_service.DEVICE_TYPES_UNAVAILABLE_DETAIL,
    }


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
