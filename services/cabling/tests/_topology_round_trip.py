"""Topologies an import could take for one another, stored through a session factory, and
the check that a file of HERD's own, imported back, changes nothing (issue #2382).

`NAMES` puts together the names a looser reading would join: a blank character at either
end, nothing but blanks, upper and lower case, the composed and the decomposed form of
one letter, line endings, quotes, and apostrophes before a formula character. No two are
equal. `CANVASES` holds one canvas of each kind an export writes, with what the format
leaves out. Used by `test_bulk.py` (SQLite) and `test_bulk_round_trip_live_pg.py`
(PostgreSQL)."""

import copy
import io
import json
import uuid
from contextlib import contextmanager
from unittest.mock import AsyncMock, patch

from app.models.connection import Connection
from app.models.topology import Topology, TopologyVersion
from sqlalchemy import select

NAMES = (
    "X",
    " X",
    "X ",
    "X  ",
    "X\t",
    "X\n",
    "X\r",
    "\u00a0X",
    "X\u3000",
    "\u200bX",
    "x",
    " ",
    "  ",
    "caf\u00e9",
    "cafe\u0301",
    "a\nb",
    "a\r\nb",
    '"X"',
    "=x",
    "'=x",
    "''=x",
    "'x",
)

ONE = {"sub": str(uuid.UUID(int=1)), "username": "one", "role": "user"}
TWO = {"sub": str(uuid.UUID(int=2)), "username": "two", "role": "user"}
ADMIN = {"sub": str(uuid.UUID(int=3)), "username": "root", "role": "admin"}
SUPERADMIN = {"sub": str(uuid.UUID(int=4)), "username": "super", "role": "superadmin"}
CALLERS = {"one": ONE, "two": TWO, "admin": ADMIN}

# Device names, two of which differ by a space at the end only; every pair is cabled on
# ports whose names do too.
DEVICES = {name: str(uuid.uuid4()) for name in ("led", "led ", "sw-a", "sw-b")}
PORTS = ("p", "p ")


def device_node(node_id: str, name: str | None, *, x: int = 0, device_id: str | None = None):
    device = {"id": device_id or DEVICES[name], "name": name, "status": "AVAILABLE"}
    if name is None:
        del device["name"]
    return {
        "id": node_id,
        "type": "deviceNode",
        "position": {"x": x, "y": 7},
        "data": {"label": name or "device", "device": device},
    }


def edge(edge_id: str, source: str, target: str, ports=("p", "p"), layer: str | None = "L1"):
    data = {"layer": layer, "source_port_name": ports[0], "target_port_name": ports[1]}
    return {"id": edge_id, "source": source, "target": target, "data": data}


def pair_canvas(first: str, second: str, x: int = 0, ports=("p", "p")) -> dict:
    """Two devices, placed, with one line between them."""
    nodes = [device_node("n1", first, x=x), device_node("n2", second, x=x + 100)]
    return {"nodes": nodes, "edges": [edge("e1", "n1", "n2", ports)]}


def _canvases() -> dict[str, dict | None]:
    plain = pair_canvas("sw-a", "sw-b")
    drawn_twice = pair_canvas("sw-a", "sw-b")
    drawn_twice["edges"] += [edge("e2", "n1", "n2"), edge("e3", "n2", "n1", ("p ", "p "))]
    legacy = pair_canvas("sw-a", "sw-b")
    legacy["edges"][0]["data"] = {"layer": " L2 ", "sourcePort": "p", "targetPort": "p"}
    lone = pair_canvas("sw-a", "sw-b")
    lone["nodes"].append(device_node("n3", "led", x=900))
    element = pair_canvas("sw-a", "sw-b")
    element["nodes"].append(
        {
            "id": "cloud",
            "type": "networkElementNode",
            "position": {"x": 1, "y": 2},
            "data": {"element": {"id": "el", "label": "WAN", "element_type": "cloud"}},
        }
    )
    element["nodes"].append(device_node("n3", "led"))
    element["edges"].append(edge("e2", "n3", "cloud", ("p", "")))
    nameless = pair_canvas("sw-a", "sw-b")
    nameless["nodes"].append(device_node("n3", None, device_id=str(uuid.uuid4())))
    no_id = pair_canvas("sw-a", "sw-b")
    del no_id["nodes"][0]["data"]["device"]["id"]
    return {
        "a line between two devices": plain,
        "lines drawn more than once": drawn_twice,
        "ports under their old keys and a spaced layer": legacy,
        "a device with no line": lone,
        "a network element": element,
        "a device with no name": nameless,
        "a device with no id": no_id,
        "devices whose names differ by an outer space": pair_canvas("led ", "led"),
        "ports whose names differ by an outer space": pair_canvas("sw-a", "sw-b", 0, ("p ", "p")),
        "no line at all": {"nodes": [device_node("n1", "sw-a")], "edges": []},
        "an empty canvas": {"nodes": [], "edges": []},
        "no canvas": None,
    }


CANVASES = _canvases()


@contextmanager
def lab_services(blocking=()):
    """Inventory knows `DEVICES` and shows a caller all of them; reservations answers
    `blocking` for every topology."""
    service = "app.services.bulk_service"
    by_id = {uuid.UUID(device_id): name for name, device_id in DEVICES.items()}
    with (
        patch(f"{service}.resolve_caller_visibility", new=AsyncMock(return_value=None)),
        patch(f"{service}.resolve_device_names", new=AsyncMock(return_value=DEVICES)),
        patch(f"{service}.fetch_device_names", new=AsyncMock(return_value=by_id)),
        patch(
            f"{service}.find_blocking_reservations", new=AsyncMock(return_value=list(blocking))
        ) as lock,
    ):
        yield lock


async def cable_every_pair(session_factory) -> None:
    ids = [uuid.UUID(i) for i in DEVICES.values()]
    async with session_factory() as db:
        for n, a in enumerate(ids):
            for b in ids[n + 1 :]:
                for port in PORTS:
                    row = {"device_a_id": a, "port_a": port, "device_b_id": b, "port_b": port}
                    db.add(Connection(**row, created_by="seed"))
        await db.commit()


async def store(session_factory, name: str, owner: dict, canvas: dict | None) -> str:
    """One stored topology with its first version, as the create and save routes leave it."""
    async with session_factory() as db:
        who = uuid.UUID(owner["sub"])
        canvas = copy.deepcopy(canvas)
        row = Topology(name=name, created_by=who, owner_name=owner["username"], canvas_data=canvas)
        db.add(row)
        await db.flush()
        db.add(
            TopologyVersion(
                topology_id=row.id,
                version_number=1,
                canvas_data=canvas,
                name=name,
                created_by=who,
                author_name=owner["username"],
            )
        )
        await db.commit()
        return str(row.id)


async def stored(session_factory) -> dict[str, dict]:
    """Every column of every topology by its id, with every column of its versions."""
    async with session_factory() as db:
        topologies = (await db.execute(select(Topology.__table__))).mappings().all()
        versions = (
            (
                await db.execute(
                    select(TopologyVersion.__table__).order_by(
                        TopologyVersion.__table__.c.version_number
                    )
                )
            )
            .mappings()
            .all()
        )
    return {
        str(t["id"]): {
            **t,
            "versions": [dict(v) for v in versions if v["topology_id"] == t["id"]],
        }
        for t in topologies
    }


async def export_file(client, fmt: str) -> bytes:
    response = await client.get("/topologies/export", params={"format": fmt})
    assert response.status_code == 200, response.text
    assert response.headers["X-Export-Skipped"] == "0"
    return response.content


async def import_file(client, content: bytes | list, fmt: str, dry_run: bool) -> list[dict]:
    if isinstance(content, list):
        content = json.dumps(content).encode()
    response = await client.post(
        "/topologies/import",
        params={"format": fmt, "dry_run": "true" if dry_run else "false"},
        files={"file": (f"x.{fmt}", io.BytesIO(content), "text/plain")},
    )
    assert response.status_code == 200, response.text
    return response.json()["rows"]


async def assert_round_trip_changes_nothing(client, session_factory, fmt: str) -> list[dict]:
    """The export, imported back by a dry run and by a commit: the same report from both,
    every stored column of every topology and version what it was, no topology and no
    version more, and the next export the same bytes. Returns the report's rows."""
    before = await stored(session_factory)
    exported = await export_file(client, fmt)
    reports = []
    for dry_run in (True, False):
        reports.append(await import_file(client, exported, fmt, dry_run))
        assert await stored(session_factory) == before
    assert reports[0] == reports[1]
    assert await export_file(client, fmt) == exported
    return reports[0]
