"""A fork's wiring rows are matched to the lines of its canvas by the line, never by a
stored edge id (issues #2283 and #2240, TOPO-FORK-27, TOPO-PRUNE-1, TOPO-FORK-26).

A line is its two devices and its chosen ports. The editor gives a line that is drawn
again a new id, and before #2283 a save left the old id on every row whose cable it kept.

The table below is every way a line can stand (``CASES``) under every step a reservation
takes (the tests): a save, a device taken off with no save, a Commit that takes a device
off, an add, a replace, and the end. Each case is one Layer 1 switch, a line under test
between A and B (or A and C), and a line C to D that no step may touch; a second fork, with
the same edge ids, must never change. The groups execution reads (``GET``) are compared
with the canvas, written out by hand.
"""

import uuid

import pytest
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.connection import Connection
from app.models.fork import ForkConnection, ForkVersion, ReservationFork
from app.models.topology import Topology
from app.services.fork_save_service import device_lines, line_keys, link_identity
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

pytestmark = pytest.mark.asyncio

HDR = {"X-Internal-Token": "test-internal-token"}
# Ids with a letter in them, so that their capitals are another spelling.
A, B, C, D, E, SW = (uuid.UUID(int=0xA0 + n) for n in range(1, 7))
ALL = [A, B, C, D, E]

# The cables, by the switch port they land on: (device, its port).
CABLES = {
    "p1": (A, "e0"),
    "p2": (B, "e0"),
    "p3": (C, "e0"),
    "p4": (D, "e0"),
    "p5": (A, "e1"),
    "p6": (B, "e1"),
    "p7": (C, "e1"),
}

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
Session = async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def setup_db(monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", HDR["X-Internal-Token"])
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with Session() as db:
        for switch_port, (device, port) in CABLES.items():
            db.add(
                Connection(
                    device_a_id=device,
                    port_a=port,
                    device_b_id=SW,
                    port_b=switch_port,
                    connection_type="L1",
                    created_by="t",
                )
            )
        await db.commit()
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture
async def client():
    async def _get_db():
        async with Session() as session:
            yield session

    app.dependency_overrides[get_db] = _get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


def _line(edge_id, a, b, port="e0") -> dict:
    """A line on ``port`` of both its devices; ``edge_id`` None draws it with no id."""
    edge = {
        "source": f"n-{a}",
        "target": f"n-{b}",
        "data": {"layer": "L1", "source_port_name": port, "target_port_name": port},
    }
    return edge if edge_id is None else {"id": edge_id, **edge}


OTHER = _line("other", C, D)


def _canvas(*lines: dict, devices=ALL) -> dict:
    names = {f"n-{d}" for d in devices}
    return {
        "nodes": [{"id": f"n-{d}", "data": {"device": {"id": str(d)}}} for d in devices],
        "edges": [line for line in lines if {line["source"], line["target"]} <= names],
    }


async def _save(client, rid, canvas, status=200) -> dict:
    resp = await client.post(
        f"/internal/forks/{rid}/save",
        json={"canvas_data": canvas, "member_device_ids": [str(d) for d in ALL]},
        headers=HDR,
    )
    assert resp.status_code == status, resp.text
    return resp.json()


async def _fork(client, *canvases) -> uuid.UUID:
    """A fork created empty and saved once with each canvas in turn."""
    rid = uuid.uuid4()
    created = await client.post(
        "/internal/forks",
        json={"reservation_id": str(rid), "member_device_ids": [str(d) for d in ALL]},
        headers=HDR,
    )
    assert created.status_code == 201, created.text
    for canvas in canvases:
        await _save(client, rid, canvas)
    return rid


async def _rows(rid) -> list[ForkConnection]:
    async with Session() as db:
        return list(
            (
                await db.execute(
                    select(ForkConnection)
                    .join(ReservationFork, ForkConnection.fork_id == ReservationFork.id)
                    .where(ReservationFork.reservation_id == rid)
                )
            ).scalars()
        )


def _switch_port(row: dict) -> str:
    return row["port_a"] if row["device_a_id"] == str(SW) else row["port_b"]


async def _groups(client, rid) -> dict:
    """The switch ports of each group of wires the fork read answers, by the group's key:
    what execution pairs."""
    resp = await client.get(f"/internal/forks/{rid}", headers=HDR)
    assert resp.status_code == 200, resp.text
    groups: dict = {}
    for wire in resp.json()["connections"]:
        groups.setdefault(wire["edge_key"], set()).add(_switch_port(wire))
    return groups


async def _versions(rid) -> int:
    async with Session() as db:
        return len(
            (
                await db.execute(
                    select(ForkVersion.id)
                    .join(ReservationFork, ForkVersion.fork_id == ReservationFork.id)
                    .where(ReservationFork.reservation_id == rid)
                )
            ).all()
        )


async def _store_ids(rid, by_switch_port: dict) -> None:
    """Write edge ids onto stored rows, as a save before #2283 left them."""
    async with Session() as db:
        for row in await _rows(rid):
            port = row.port_a if row.device_a_id == SW else row.port_b
            if port in by_switch_port:
                await db.execute(
                    update(ForkConnection)
                    .where(ForkConnection.id == row.id)
                    .values(edge_key=by_switch_port[port])
                )
        await db.commit()


async def _forget_paths(rid) -> None:
    """Take the stored paths off the fork's versions, as before migration 0017."""
    async with Session() as db:
        fork_id = await db.scalar(
            select(ReservationFork.id).where(ReservationFork.reservation_id == rid)
        )
        await db.execute(
            update(ForkVersion).where(ForkVersion.fork_id == fork_id).values(link_paths=None)
        )
        await db.commit()


def _made_key(canvas: dict) -> str:
    ((_idx, info),) = [line for line in device_lines(canvas) if line[1][4] is None]
    return line_keys(device_lines(canvas))[link_identity(*info[:4])]


# Each case gives the reservation's fork: (its id, the lines of its canvas, the groups its
# wires must read as beside the untouched line). The line under test always ends on A and
# B, but for `moved_before`, where it ended on B once and ends on C now.


async def _unchanged(client):
    rid = await _fork(client, _canvas(_line("e1", A, B), OTHER))
    return rid, [_line("e1", A, B)], {"e1": {"p1", "p2"}}


async def _redrawn(client):
    rid = await _fork(client, _canvas(_line("e1", A, B), OTHER), _canvas(_line("e1x", A, B), OTHER))
    return rid, [_line("e1x", A, B)], {"e1x": {"p1", "p2"}}


async def _device_ids_in_capitals(client):
    """A canvas written through the API may spell a device's id in any case."""
    canvas = _canvas(_line("e1", A, B), OTHER)
    for node in canvas["nodes"]:
        node["data"]["device"]["id"] = node["data"]["device"]["id"].upper()
    rid = await _fork(client, canvas)
    return rid, [_line("e1", A, B)], {"e1": {"p1", "p2"}}


async def _moved_with_a_new_line_on_the_old_ports(client):
    lines = [_line("e1", A, B, "e1"), _line("e2", A, B)]
    rid = await _fork(client, _canvas(_line("e1", A, B), OTHER), _canvas(*lines, OTHER))
    return rid, lines, {"e1": {"p5", "p6"}, "e2": {"p1", "p2"}}


async def _no_id(client):
    line = _line(None, A, B)
    rid = await _fork(client, _canvas(line, OTHER))
    return rid, [line], {_made_key(_canvas(line, OTHER)): {"p1", "p2"}}


async def _two_with_no_id(client):
    lines = [_line(None, A, B), _line(None, A, B, "e1")]
    rid = await _fork(client, _canvas(*lines, OTHER))
    first, second = (_made_key(_canvas(line)) for line in lines)
    assert first != second
    return rid, lines, {first: {"p1", "p2"}, second: {"p5", "p6"}}


async def _one_id_twice(client):
    lines = [_line("e1", A, B), _line("e1", A, B, "e1")]
    rid = await _fork(client, _canvas(*lines, OTHER))
    return (
        rid,
        lines,
        {"e1": {"p1", "p2"}, _made_key(_canvas(_line(None, A, B, "e1"))): {"p5", "p6"}},
    )


async def _stale(client):
    rid, lines, groups = await _redrawn(client)
    await _store_ids(rid, {"p1": "e1", "p2": "e1"})
    return rid, lines, groups


async def _half_stale(client):
    rid, lines, groups = await _redrawn(client)
    await _store_ids(rid, {"p1": "e1"})
    return rid, lines, groups


async def _stale_on_another_lines_id(client):
    rid, lines, groups = await _moved_with_a_new_line_on_the_old_ports(client)
    await _store_ids(rid, {"p1": "e1", "p2": "e1"})
    return rid, lines, groups


async def _no_stored_paths(client):
    rid, lines, groups = await _stale(client)
    await _forget_paths(rid)
    return rid, lines, groups


async def _no_stored_paths_and_no_ids(client):
    rid, lines, groups = await _no_id(client)
    await _store_ids(rid, {"p1": None, "p2": None})
    await _forget_paths(rid)
    return rid, lines, groups


CASES = {
    "unchanged": _unchanged,
    "redrawn": _redrawn,
    "device_ids_in_capitals": _device_ids_in_capitals,
    "moved": _moved_with_a_new_line_on_the_old_ports,
    "no_id": _no_id,
    "two_with_no_id": _two_with_no_id,
    "one_id_twice": _one_id_twice,
    "stale": _stale,
    "half_stale": _half_stale,
    "stale_on_another_lines_id": _stale_on_another_lines_id,
    "no_stored_paths": _no_stored_paths,
    "no_stored_paths_and_no_ids": _no_stored_paths_and_no_ids,
}


@pytest.fixture(params=sorted(CASES))
async def case(request, client):
    """A case's fork, beside a second fork with the same edge ids on other cables, whose
    rows are the same at the end."""
    second = await _fork(client, _canvas())
    async with Session() as db:
        fork_id = await db.scalar(
            select(ReservationFork.id).where(ReservationFork.reservation_id == second)
        )
        for key in ("e1", "e1x", "e2", "other"):
            db.add(
                ForkConnection(
                    fork_id=fork_id,
                    device_a_id=uuid.uuid4(),
                    port_a="x",
                    device_b_id=B,
                    port_b=f"far-{key}",
                    layer="L1",
                    edge_key=key,
                    created_by="t",
                )
            )
        await db.commit()

    def as_stored(rows):
        return sorted((str(r.id), r.port_b, r.edge_key) for r in rows)

    before = as_stored(await _rows(second))
    rid, lines, groups = await CASES[request.param](client)
    yield rid, lines, {**groups, "other": {"p3", "p4"}}
    assert as_stored(await _rows(second)) == before
    assert await _versions(second) == 2


async def _prune(client, rid, *devices) -> dict:
    resp = await client.post(
        f"/internal/forks/{rid}/prune-devices",
        json={"device_ids": [str(d) for d in devices]},
        headers=HDR,
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _validate(client, rid, members) -> dict:
    resp = await client.post(
        f"/internal/forks/{rid}/validate",
        json={"member_device_ids": [str(d) for d in members]},
        headers=HDR,
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _pull(switch_port: str) -> None:
    async with Session() as db:
        await db.execute(delete(Connection).where(Connection.port_b == switch_port))
        await db.commit()


async def test_the_fork_read_groups_the_wires_as_the_canvas_draws_them(client, case):
    """With no save in between, so a row stored before #2283 reads right at once."""
    rid, _lines, groups = case
    before = [(r.id, r.edge_key) for r in await _rows(rid)]
    assert await _groups(client, rid) == groups
    assert [(r.id, r.edge_key) for r in await _rows(rid)] == before


async def test_a_save_changes_no_cable_and_stores_each_lines_present_key(client, case):
    rid, lines, groups = case
    saved = await _save(client, rid, _canvas(*lines, OTHER))
    assert (saved["released"], saved["built"]) == ([], [])
    assert saved["unchanged_count"] == sum(len(ports) for ports in groups.values())
    stored: dict = {}
    for row in await _rows(rid):
        stored.setdefault(row.edge_key, set()).add(
            row.port_a if row.device_a_id == SW else row.port_b
        )
    assert stored == groups


async def test_a_device_taken_off_releases_every_cable_of_its_lines(client, case):
    """Edit Resources: the device set changes and no canvas is saved."""
    rid, _lines, groups = case
    versions = await _versions(rid)
    pruned = await _prune(client, rid, B)
    assert pruned["changed"] is True
    going = set().union(*(ports for key, ports in groups.items() if key != "other"))
    assert sorted(_switch_port(w) for w in pruned["released"]) == sorted(going)
    assert await _groups(client, rid) == {"other": {"p3", "p4"}}
    assert await _versions(rid) == versions + 1
    async with Session() as db:
        saved = await db.scalar(
            select(ForkVersion.canvas_data)
            .join(ReservationFork, ForkVersion.fork_id == ReservationFork.id)
            .where(ReservationFork.reservation_id == rid)
            .order_by(ForkVersion.version_number.desc())
            .limit(1)
        )
    assert {node["id"] for node in saved["nodes"]} == {f"n-{d}" for d in ALL if d != B}

    again = await _prune(client, rid, B)
    assert (again["changed"], again["released"]) == (False, [])
    assert await _versions(rid) == versions + 1


async def test_a_commit_without_the_device_leaves_nothing_for_the_prune(client, case):
    rid, _lines, groups = case
    saved = await _save(client, rid, _canvas(OTHER, devices=[A, C, D, E]))
    going = set().union(*(ports for key, ports in groups.items() if key != "other"))
    assert sorted(_switch_port(w) for w in saved["released"]) == sorted(going)
    assert await _groups(client, rid) == {"other": {"p3", "p4"}}
    assert (await _prune(client, rid, B))["changed"] is False


async def test_an_add_is_judged_by_the_wired_lines(client, case):
    rid, lines, _groups_ = case
    assert (await _validate(client, rid, ALL))["valid"] is True
    await _pull("p2")
    refused = await _validate(client, rid, ALL)
    (at_p2,) = [line for line in lines if line["data"]["target_port_name"] == "e0"]
    assert [(e["edge_id"], e["reason"]) for e in refused["invalid_edges"]] == [
        (at_p2.get("id", ""), "no_port_path")
    ]


async def test_a_replace_is_judged_without_the_device_that_leaves(client, case):
    """B is replaced by E while the cable of B's line is gone: nothing to refuse, and the
    prune that follows still releases the whole line."""
    rid, _lines, groups = case
    await _pull("p2")
    assert (await _validate(client, rid, [A, C, D, E]))["valid"] is True
    await _pull("p3")
    assert (await _validate(client, rid, [A, C, D, E]))["valid"] is False
    going = set().union(*(ports for key, ports in groups.items() if key != "other"))
    pruned = await _prune(client, rid, B)
    assert sorted(_switch_port(w) for w in pruned["released"]) == sorted(going)


async def test_the_end_keeps_the_record_grouped_as_drawn(client, case):
    """Execution releases an ended reservation from its own ledgers; the archived fork is
    the record, and its rows are left as they are."""
    rid, _lines, groups = case
    before = sorted((str(r.id), r.edge_key or "") for r in await _rows(rid))
    archived = await client.post(f"/internal/forks/{rid}/archive", headers=HDR)
    assert archived.status_code == 200
    assert await _groups(client, rid) == groups
    assert sorted((str(r.id), r.edge_key or "") for r in await _rows(rid)) == before


# --- A line whose far end moved -------------------------------------------------------


@pytest.mark.parametrize("edge_id", ["e2", "e1", None], ids=["new_id", "same_id", "no_id"])
async def test_a_moved_far_end_groups_the_kept_cable_with_the_new_one(client, edge_id):
    """Issue #2283: A to B is deleted and A to C drawn, in one save. A's cable is kept,
    and reads as half of the new line."""
    rid = await _fork(client, _canvas(_line("e1", A, B)))
    moved = _line(edge_id, A, C)
    saved = await _save(client, rid, _canvas(moved))
    assert [_switch_port(w) for w in saved["released"]] == ["p2"]
    assert [_switch_port(w) for w in saved["built"]] == ["p3"]
    assert saved["unchanged_count"] == 1
    key = edge_id or _made_key(_canvas(moved))
    assert await _groups(client, rid) == {key: {"p1", "p3"}}
    assert {row.edge_key for row in await _rows(rid)} == {key}


async def _moved_before(client, *, paths: bool) -> uuid.UUID:
    """A fork whose line moved from B to C before #2283: its rows carry two ids."""
    rid = await _fork(client, _canvas(_line("e1", A, B)), _canvas(_line("e2", A, C)))
    await _store_ids(rid, {"p1": "e1"})
    if not paths:
        await _forget_paths(rid)
    return rid


@pytest.mark.parametrize("paths", [True, False], ids=["paths_stored", "no_paths_stored"])
async def test_a_line_moved_before_the_change_reads_right_and_a_prune_applies_it(client, paths):
    """No cable of B is left to release, but the rows were grouped wrongly, so what
    execution applied from them is not what the canvas draws. The prune appends the version
    that makes execution apply the fork again, once."""
    rid = await _moved_before(client, paths=paths)
    assert await _groups(client, rid) == {"e2": {"p1", "p3"}}
    pruned = await _prune(client, rid, B)
    assert (pruned["changed"], pruned["released"], pruned["version_number"]) == (True, [], 4)
    assert {row.edge_key for row in await _rows(rid)} == {"e2"}
    assert (await _prune(client, rid, B))["changed"] is False
    assert await _versions(rid) == 4


async def test_a_prune_of_a_line_only_drawn_again_appends_nothing(client):
    """Its rows carry an old id alike, so they were never grouped wrongly."""
    rid, _lines, groups = await _stale(client)
    versions = await _versions(rid)
    pruned = await _prune(client, rid, E)
    assert (pruned["changed"], await _versions(rid)) == (False, versions)
    assert await _groups(client, rid) == {**groups, "other": {"p3", "p4"}}


@pytest.mark.parametrize("stored", ["e1", None], ids=["one_id", "no_id"])
async def test_two_lines_stored_under_one_id_get_their_version_from_a_prune(client, stored):
    """The rows of two lines that share an id, or have none, were grouped as one line. A
    prune of a device neither ends on puts both right with one version."""
    rid = await _fork(client, _canvas(_line("e1", A, B), OTHER))
    await _store_ids(rid, dict.fromkeys(["p1", "p2", "p3", "p4"], stored))
    versions = await _versions(rid)
    pruned = await _prune(client, rid, E)
    assert (pruned["changed"], pruned["released"]) == (True, [])
    assert await _versions(rid) == versions + 1
    assert await _groups(client, rid) == {"e1": {"p1", "p2"}, "other": {"p3", "p4"}}
    assert (await _prune(client, rid, E))["changed"] is False


@pytest.fixture
async def shared_cable(client, monkeypatch):
    """A fork of two lines, A to B and A to C, through a panel A reaches over one cable:
    (its id, the canvas, what reads the key of each panel port from the store, and what
    reads it from the fork read)."""

    async def no_switches(device_ids):
        return {device_id: "Patch panel" for device_id in device_ids}

    monkeypatch.setattr("app.services.fork_save_service.fetch_device_types", no_switches)
    panel = uuid.uuid4()
    async with Session() as db:
        for device, far in ((A, "in"), (B, "out1"), (C, "out2")):
            db.add(
                Connection(
                    device_a_id=device,
                    port_a="x",
                    device_b_id=panel,
                    port_b=far,
                    connection_type="L1",
                    created_by="t",
                )
            )
        await db.commit()
    canvas = _canvas(_line("ab", A, B, "x"), _line("ac", A, C, "x"))
    rid = await _fork(client, canvas)

    async def stored():
        rows = await _rows(rid)
        return {r.port_a if r.device_a_id == panel else r.port_b: r.edge_key for r in rows}

    async def read():
        wires = (await client.get(f"/internal/forks/{rid}", headers=HDR)).json()["connections"]
        return {
            w["port_a"] if w["device_a_id"] == str(panel) else w["port_b"]: w["edge_key"]
            for w in wires
        }

    return rid, canvas, stored, read


async def test_a_cable_two_lines_share_stays_for_the_line_that_stays(client, shared_cable):
    """A to the panel is one cable under two lines. Taking B off ends one of them; the
    cable is the other's then, by its key too."""
    rid, _drawn, stored, _read = shared_cable
    assert await stored() == {"in": "ab", "out1": "ab", "out2": "ac"}
    assert len((await _prune(client, rid, B))["released"]) == 1
    assert await stored() == {"in": "ac", "out2": "ac"}


async def test_a_cable_two_staying_lines_share_reads_as_a_save_stores_it(client, shared_cable):
    """It goes to the first line in canvas order, before a save that changes nothing and
    after it, so the save gives execution nothing to do."""
    rid, canvas, stored, read = shared_cable
    first = {"in": "ab", "out1": "ab", "out2": "ac"}
    assert await read() == first
    saved = await _save(client, rid, canvas)
    assert (saved["released"], saved["built"]) == ([], [])
    assert await stored() == first
    assert await read() == first


async def test_a_cable_stored_twice_goes_with_both_its_rows(client):
    """An activation before #2283 wrote a row for each way two lines cross one cable."""
    rid = await _fork(client, _canvas(_line("e1", A, B)))
    async with Session() as db:
        fork_id = await db.scalar(
            select(ReservationFork.id).where(ReservationFork.reservation_id == rid)
        )
        for row in await _rows(rid):
            db.add(
                ForkConnection(
                    fork_id=fork_id,
                    device_a_id=row.device_b_id,
                    port_a=row.port_b,
                    device_b_id=row.device_a_id,
                    port_b=row.port_a,
                    layer="L1",
                    edge_key="e9",
                    created_by="t",
                )
            )
        await db.commit()
    assert len(await _rows(rid)) == 4
    await _save(client, rid, _canvas())
    assert await _rows(rid) == []


async def test_two_lines_drawn_opposite_ways_over_one_cable_store_it_once(client):
    """An activation writes the rows as they are resolved. The first line chooses no port,
    so both take the one path between A and B on e0, one from each end."""
    lines = [_line("e1", A, B), _line("e2", B, A)]
    lines[0]["data"] = {"layer": "L1"}
    rid = uuid.uuid4()
    async with Session() as db:
        topology = Topology(name="t", created_by=uuid.uuid4(), canvas_data=_canvas(*lines))
        db.add(topology)
        await db.commit()
        body = {
            "reservation_id": str(rid),
            "parent_topology_id": str(topology.id),
            "member_device_ids": [str(d) for d in ALL],
        }
    created = await client.post("/internal/forks", json=body, headers=HDR)
    assert created.status_code == 201, created.text
    assert sorted(r.edge_key for r in await _rows(rid)) == ["e1", "e1"]


# --- A saved canvas that cannot be read ------------------------------------------------


@pytest.mark.parametrize("paths", [True, False], ids=["paths_stored", "no_paths_stored"])
async def test_an_unreadable_saved_canvas_still_releases_whole_lines(client, paths):
    rid = await _fork(client, _canvas(_line("e1", A, B), OTHER))
    if not paths:
        await _forget_paths(rid)
    async with Session() as db:
        await db.execute(update(ForkVersion).values(canvas_data={"nodes": [3], "edges": []}))
        await db.commit()
    pruned = await _prune(client, rid, B)
    assert sorted(_switch_port(w) for w in pruned["released"]) == ["p1", "p2"]
    assert [ports for ports in (await _groups(client, rid)).values()] == [{"p3", "p4"}]


async def test_two_prunes_over_an_unreadable_canvas_each_release_whole_lines(client):
    """The first prune's version holds neither a canvas nor paths, so the second knows no
    line but by the stored keys. That is not a canvas with no lines: every cable of the
    lines on the second device goes."""
    rid = await _fork(client, _canvas(_line("e1", A, B), OTHER))
    await _forget_paths(rid)
    async with Session() as db:
        await db.execute(update(ForkVersion).values(canvas_data={"nodes": [3], "edges": []}))
        await db.commit()
    first = await _prune(client, rid, D)
    assert sorted(_switch_port(w) for w in first["released"]) == ["p3", "p4"]
    assert await _groups(client, rid) == {"e1": {"p1", "p2"}}
    second = await _prune(client, rid, B)
    assert sorted(_switch_port(w) for w in second["released"]) == ["p1", "p2"]
    assert await _rows(rid) == []


async def test_the_fork_read_says_its_wires_are_keyed_by_line(client):
    """Execution applies nothing from an answer without it (WIRE-ORDER-6)."""
    rid = await _fork(client, _canvas(_line("e1", A, B)))
    resp = await client.get(f"/internal/forks/{rid}", headers=HDR)
    assert resp.json()["wires_keyed_by_line"] is True
