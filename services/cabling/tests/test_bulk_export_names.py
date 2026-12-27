"""A topology export names the devices the topology holds now (issue #2442, TOPO-BULK-26),
through the service's own routes.

A canvas stores each device's id and the name it had when the canvas was saved. Inventory
is stood in for by one `Inventory`, whose devices a test renames, deletes, and registers
between the save and the export: its batch read by id and its visible devices answer
through one ``httpx.MockTransport`` behind the real ``call_service``, and the import's
name lookup reads the same devices.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import uuid
from unittest.mock import patch

import httpx
import pytest
from app.config import settings
from app.database import Base, get_db
from app.dependencies import get_current_user_payload
from app.main import app
from app.services import device_types
from herd_common.internal_client import internal_client_lifespan
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests import _topology_round_trip as lab

TOKEN = "test-internal-token"
BEARER = {"Authorization": "Bearer the-callers-own-token"}
NAMES_DETAIL = (
    "Could not read device names from inventory; nothing was exported. Retry the request."
)
VISIBILITY_DETAIL = "Could not verify device visibility; nothing was exported. Retry the request."

SW_A, SW_B = lab.DEVICES["sw-a"], lab.DEVICES["sw-b"]
LED, LED_SPACED = lab.DEVICES["led"], lab.DEVICES["led "]

test_engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(test_engine, expire_on_commit=False)

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
async def setup_db(monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", TOKEN)
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


class Inventory:
    """The devices inventory has now, by id, and what it was asked."""

    def __init__(self) -> None:
        self.names = {device_id: name for name, device_id in lab.DEVICES.items()}
        # The devices a non-admin may see; None for all of them.
        self.visible: set[str] | None = None
        self.asked: list[list[str]] = []
        self.visibility_calls = 0
        # Per batch read, in order: an answer in place of the devices' names.
        self.answers: list[httpx.Response | Exception | None] = []
        self.visibility_answer: httpx.Response | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/device-groups/visible-devices":
            self.visibility_calls += 1
            assert request.headers["Authorization"] == BEARER["Authorization"]
            seen = self.names if self.visible is None else self.visible
            return self.visibility_answer or httpx.Response(200, json={"device_ids": list(seen)})
        assert (request.method, request.url.path) == ("POST", "/internal/devices/batch")
        assert request.headers["X-Internal-Token"] == TOKEN
        ids = json.loads(request.content)["device_ids"]
        self.asked.append(ids)
        scripted = self.answers.pop(0) if self.answers else None
        if isinstance(scripted, Exception):
            raise scripted
        return scripted or httpx.Response(
            200, json=[{"id": i, "name": self.names[i]} for i in ids if i in self.names]
        )

    async def resolve(self, names: list[str]) -> dict[str, str]:
        now = {name: device_id for device_id, name in self.names.items()}
        assert len(now) == len(self.names), "two devices of one name"
        return {name: now[name] for name in names if name in now}


@pytest.fixture
async def inventory():
    fake = Inventory()
    async with internal_client_lifespan(transport=httpx.MockTransport(fake.handler)):
        with patch("app.services.bulk_service.resolve_device_names", new=fake.resolve):
            yield fake


@contextlib.asynccontextmanager
async def _client(payload: dict):
    async def db():
        async with TestSessionLocal() as session:
            yield session

    app.dependency_overrides[get_current_user_payload] = lambda: payload
    app.dependency_overrides[get_db] = db
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test", headers=BEARER
        ) as client:
            yield client
    finally:
        app.dependency_overrides.clear()


def _named(content: bytes, fmt: str) -> dict[str, list[str | None]]:
    """The device names of each topology of an export, by the topology's name: a JSON
    item's nodes in order, or the two ends of a topology's one CSV line."""
    if fmt == "json":
        return {
            item["name"]: [n["data"]["device"].get("name") for n in item["canvas"]["nodes"]]
            for item in json.loads(content)["items"]
        }
    lines = [line.split(",") for line in content.decode().splitlines()[1:]]
    assert len({cells[0] for cells in lines}) == len(lines)
    return {cells[0]: [cells[1], cells[3]] for cells in lines}


async def _export(client: AsyncClient, fmt: str) -> httpx.Response:
    return await client.get("/topologies/export", params={"format": fmt})


# What the file names, and what an import of it does -------------------------------------


@pytest.mark.parametrize("fmt", ["json", "csv"])
@pytest.mark.parametrize("caller", ["one", "admin"])
@pytest.mark.parametrize(
    ("renamed", "named"),
    [
        ({SW_A: "core-1"}, ["core-1", "sw-b"]),
        ({SW_A: "core-1", LED: "sw-a"}, ["core-1", "sw-b"]),
        ({SW_A: "sw-b", SW_B: "sw-a"}, ["sw-b", "sw-a"]),
        ({SW_A: "=core", SW_B: "core "}, ["=core", "core "]),
    ],
    ids=["renamed", "old_name_given_to_another", "swapped", "names_a_file_could_change"],
)
async def test_an_export_after_a_rename_imported_back_changes_nothing_stored(
    inventory, renamed, named, caller, fmt
):
    """The file names each device as it is called now, whoever has its old name, and the
    file imported back, by a dry run and by a commit, leaves every canvas and version as
    it was. `Beside` holds the devices whose names did not change, or were taken."""
    await lab.cable_every_pair(TestSessionLocal)
    await lab.store(TestSessionLocal, "Lab", lab.ONE, lab.pair_canvas("sw-a", "sw-b"))
    await lab.store(TestSessionLocal, "Beside", lab.ONE, lab.pair_canvas("led", "led "))
    inventory.names.update(renamed)
    async with _client(lab.CALLERS[caller]) as client:
        exported = await lab.export_file(client, fmt)
        rows = await lab.assert_round_trip_changes_nothing(client, TestSessionLocal, fmt)
    written = [f"'{n}" if fmt == "csv" and n.startswith("=") else n for n in named]
    assert _named(exported, fmt) == {
        "Lab": written,
        "Beside": [inventory.names[LED], inventory.names[LED_SPACED]],
    }
    assert [(r["identity"], r["action"], r["reason"]) for r in rows] == [
        ("Beside", "update", None),
        ("Lab", "update", None),
    ]


@pytest.mark.parametrize("fmt", ["json", "csv"])
@pytest.mark.parametrize("kind", sorted(lab.CANVASES))
async def test_a_canvas_of_any_kind_is_unchanged_after_every_device_is_renamed(
    inventory, kind, fmt
):
    """Beside the canvas of each kind, one whose devices kept their names. A canvas that
    names a device by name only holds that name, so its device keeps it here."""
    await lab.cable_every_pair(TestSessionLocal)
    await lab.store(TestSessionLocal, "Kind", lab.ONE, lab.CANVASES[kind])
    kept = SW_A if kind == "a device with no id" else None
    for device_id, name in list(inventory.names.items()):
        if device_id != kept:
            inventory.names[device_id] = f"now {name}"
    async with _client(lab.ONE) as client:
        await lab.assert_round_trip_changes_nothing(client, TestSessionLocal, fmt)


@pytest.mark.parametrize("fmt", ["json", "csv"])
async def test_a_node_with_no_name_gets_none_from_a_named_node_of_its_device(inventory, fmt):
    """A canvas may hold a device twice. A name given to the node that stores none would
    make the import of the unchanged file write a version."""
    canvas = lab.pair_canvas("sw-a", "sw-b")
    canvas["nodes"].append(lab.device_node("n3", None, device_id=SW_A))
    await lab.cable_every_pair(TestSessionLocal)
    await lab.store(TestSessionLocal, "Lab", lab.ONE, canvas)
    inventory.names[SW_A] = "core-1"
    async with _client(lab.ONE) as client:
        exported = await lab.export_file(client, fmt)
        await lab.assert_round_trip_changes_nothing(client, TestSessionLocal, fmt)
    named = ["core-1", "sw-b"] + ([None] if fmt == "json" else [])
    assert _named(exported, fmt) == {"Lab": named}


@pytest.mark.parametrize("fmt", ["json", "csv"])
@pytest.mark.parametrize("caller", ["one", "admin"])
@pytest.mark.parametrize("stored_id", [str(uuid.UUID(int=7)), "zz"], ids=["gone", "not_a_uuid"])
async def test_a_device_deleted_and_registered_again_is_joined_by_its_name(
    inventory, stored_id, caller, fmt
):
    """Inventory no longer has the stored id, so the file holds the stored name, and an
    import joins the topology to the device that has it now, with a version. The same goes
    for a stored id that is not a UUID, which no device can have."""
    canvas = lab.pair_canvas("sw-a", "sw-b")
    canvas["nodes"][0]["data"]["device"]["id"] = stored_id
    await lab.cable_every_pair(TestSessionLocal)
    own = await lab.store(TestSessionLocal, "Lab", lab.ONE, canvas)
    other = await lab.store(TestSessionLocal, "Beside", lab.ONE, lab.pair_canvas("led", "sw-b"))
    before = await lab.stored(TestSessionLocal)
    async with _client(lab.CALLERS[caller]) as client:
        exported = await lab.export_file(client, fmt)
        assert _named(exported, fmt) == {"Lab": ["sw-a", "sw-b"], "Beside": ["led", "sw-b"]}
        rehearsed = await lab.import_file(client, exported, fmt, True)
        assert await lab.stored(TestSessionLocal) == before
        assert await lab.import_file(client, exported, fmt, False) == rehearsed
    assert [r["action"] for r in rehearsed] == ["update", "update"]
    after = await lab.stored(TestSessionLocal)
    assert after[other] == before[other]
    held = [n["data"]["device"]["id"] for n in after[own]["canvas_data"]["nodes"]]
    assert held == [SW_A, SW_B]
    assert [v["canvas_data"] for v in after[own]["versions"]] == [canvas, after[own]["canvas_data"]]


@pytest.mark.parametrize("fmt", ["json", "csv"])
async def test_a_deleted_device_whose_name_is_free_rejects_its_row(inventory, fmt):
    await lab.cable_every_pair(TestSessionLocal)
    await lab.store(TestSessionLocal, "Lab", lab.ONE, lab.pair_canvas("sw-a", "sw-b"))
    del inventory.names[SW_A]
    inventory.names[SW_B] = "core-2"
    before = await lab.stored(TestSessionLocal)
    async with _client(lab.ONE) as client:
        exported = await lab.export_file(client, fmt)
        [row] = await lab.import_file(client, exported, fmt, False)
    assert _named(exported, fmt) == {"Lab": ["sw-a", "core-2"]}
    assert (row["action"], row["reason"]) == ("reject", "unresolved device names: sw-a")
    assert await lab.stored(TestSessionLocal) == before


# Whose names the caller is given ----------------------------------------------------------


@pytest.mark.parametrize("fmt", ["json", "csv"])
async def test_a_device_the_caller_may_not_see_keeps_its_stored_name(inventory, fmt):
    """Any signed-in user exports every topology. Of two renamed devices a non-admin reads
    the new name of the one they may see; the other is not asked about, and its new name
    is nowhere in the file. An admin reads both, with no visibility lookup."""
    await lab.store(TestSessionLocal, "Lab", lab.TWO, lab.pair_canvas("sw-a", "sw-b"))
    inventory.names.update({SW_A: "core-1", SW_B: "secret-2"})
    inventory.visible = {SW_A, LED}
    async with _client(lab.ONE) as client:
        exported = await lab.export_file(client, fmt)
    assert _named(exported, fmt) == {"Lab": ["core-1", "sw-b"]}
    assert b"secret-2" not in exported
    assert inventory.asked == [[SW_A]]
    assert inventory.visibility_calls == 1
    async with _client(lab.ADMIN) as client:
        exported = await lab.export_file(client, fmt)
    assert _named(exported, fmt) == {"Lab": ["core-1", "secret-2"]}
    assert inventory.asked[1:] == [sorted([SW_A, SW_B])]
    assert inventory.visibility_calls == 1


async def test_a_hidden_device_and_a_deleted_one_are_exported_alike(inventory):
    canvas = lab.pair_canvas("sw-a", "sw-b")
    await lab.store(TestSessionLocal, "Lab", lab.ONE, canvas)
    inventory.names[SW_A] = "core-1"
    inventory.visible = {SW_B}
    async with _client(lab.ONE) as client:
        hidden = await lab.export_file(client, "json")
        del inventory.names[SW_A]
        assert await lab.export_file(client, "json") == hidden
    assert _named(hidden, "json") == {"Lab": ["sw-a", "sw-b"]}


# What is asked ------------------------------------------------------------------------------


async def test_every_device_is_asked_about_once_in_batches_the_route_takes(inventory):
    """501 devices over two topologies that share one: two batch reads, of 500 and of 1,
    and a name from each."""
    ids = sorted(str(uuid.uuid4()) for _ in range(501))
    inventory.names = {device_id: f"now-{n}" for n, device_id in enumerate(ids)}
    nodes = [lab.device_node(f"n{n}", "then", device_id=i) for n, i in enumerate(ids)]
    first, second = nodes[:300], [nodes[0], *nodes[300:]]
    await lab.store(TestSessionLocal, "First", lab.ONE, {"nodes": first, "edges": []})
    await lab.store(TestSessionLocal, "Second", lab.ONE, {"nodes": second, "edges": []})
    async with _client(lab.ADMIN) as client:
        exported = await lab.export_file(client, "json")
    assert inventory.asked == [ids[:500], ids[500:]]
    assert _named(exported, "json") == {
        "First": [f"now-{n}" for n in range(300)],
        "Second": ["now-0", *(f"now-{n}" for n in range(300, 501))],
    }


@pytest.mark.parametrize("fmt", ["json", "csv"])
async def test_an_export_that_names_no_device_asks_inventory_nothing(inventory, fmt):
    """A node with no name is exported without one, and an id inventory could not hold is
    not sent. A topology left out for its canvas (TOPO-BULK-24) is not asked about."""
    canvas = lab.pair_canvas("sw-a", "sw-b")
    del canvas["nodes"][0]["data"]["device"]["name"]
    canvas["nodes"][1]["data"]["device"]["id"] = "not-a-uuid"
    await lab.store(TestSessionLocal, "Lab", lab.ONE, canvas)
    unreadable = lab.pair_canvas("led", "led ")
    unreadable["nodes"].append("bad")
    await lab.store(TestSessionLocal, "Unreadable", lab.ONE, unreadable)
    async with _client(lab.ONE) as client:
        resp = await _export(client, fmt)
    assert (resp.status_code, resp.headers["X-Export-Skipped"]) == (200, "1")
    assert _named(resp.content, fmt) == {"Lab": [None if fmt == "json" else "", "sw-b"]}
    assert (inventory.asked, inventory.visibility_calls) == ([], 0)


# When inventory cannot say ------------------------------------------------------------------

_BATCH = [{"id": SW_A, "name": "core-1"}, {"id": SW_B, "name": "core-2"}]
_UNUSABLE = {
    "unreachable": (httpx.ConnectError("secret-host"), "ConnectError"),
    "timeout": (httpx.ReadTimeout("secret-host"), "ReadTimeout"),
    "status_500": (httpx.Response(500, json=_BATCH), "status 500"),
    "status_403": (httpx.Response(403, json=_BATCH), "status 403"),
    "not_json": (httpx.Response(200, content=b"secret"), "not_json"),
    "not_a_list": (httpx.Response(200, json={"items": _BATCH}), "wrong_type"),
    "id_missing": (httpx.Response(200, json=[*_BATCH, {"name": "x"}]), "wrong_field"),
    "name_missing": (httpx.Response(200, json=[_BATCH[0], {"id": SW_B}]), "wrong_field"),
    "name_null": (httpx.Response(200, json=[_BATCH[0], {"id": SW_B, "name": None}]), "wrong_field"),
    "name_empty": (httpx.Response(200, json=[_BATCH[0], {"id": SW_B, "name": ""}]), "wrong_field"),
    "name_number": (httpx.Response(200, json=[_BATCH[0], {"id": SW_B, "name": 1}]), "wrong_field"),
}


@pytest.mark.parametrize("fmt", ["json", "csv"])
@pytest.mark.parametrize("kind", sorted(_UNUSABLE))
async def test_an_export_whose_names_cannot_be_read_is_a_503(inventory, caplog, kind, fmt):
    """Never a file with a stored name in place of one that could not be checked. The
    answer names nothing of the failure and the log its class or fixed reason only."""
    answer, reason = _UNUSABLE[kind]
    await lab.store(TestSessionLocal, "Lab", lab.ONE, lab.pair_canvas("sw-a", "sw-b"))
    inventory.answers = [answer]
    async with _client(lab.ONE) as client:
        with caplog.at_level(logging.WARNING, logger="app.services.bulk_service"):
            resp = await _export(client, fmt)
        assert (resp.status_code, resp.json()) == (503, {"detail": NAMES_DETAIL})
        assert (await _export(client, fmt)).status_code == 200
    assert [r.getMessage() for r in caplog.records if r.name == "app.services.bulk_service"] == [
        f"export_device_names_unavailable reason={reason}"
    ]


async def test_a_later_batch_that_fails_gives_no_file_of_the_names_read_so_far(
    inventory, monkeypatch
):
    monkeypatch.setattr(device_types, "INVENTORY_BATCH_MAX_IDS", 1)
    await lab.store(TestSessionLocal, "Lab", lab.ONE, lab.pair_canvas("sw-a", "sw-b"))
    inventory.answers = [None, httpx.Response(500)]
    async with _client(lab.ONE) as client:
        resp = await _export(client, "json")
    assert (resp.status_code, resp.json()) == (503, {"detail": NAMES_DETAIL})
    assert len(inventory.asked) == 2


async def test_a_name_read_that_hangs_is_given_up_at_the_deadline(inventory, monkeypatch, caplog):
    assert device_types.EXPORT_NAMES_DEADLINE_SECONDS == 20.0
    monkeypatch.setattr(device_types, "EXPORT_NAMES_DEADLINE_SECONDS", 0.05)

    async def hang(*_args, **_kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(device_types, "call_service", hang)
    await lab.store(TestSessionLocal, "Lab", lab.ADMIN, lab.pair_canvas("sw-a", "sw-b"))
    async with _client(lab.ADMIN) as client:
        async with asyncio.timeout(10):
            resp = await _export(client, "json")
    assert (resp.status_code, resp.json()) == (503, {"detail": NAMES_DETAIL})
    assert "export_device_names_unavailable reason=TimeoutError" in caplog.messages


async def test_an_export_whose_callers_devices_cannot_be_read_is_a_503(inventory):
    """For a non-admin only: an admin's export makes no visibility lookup."""
    await lab.store(TestSessionLocal, "Lab", lab.ONE, lab.pair_canvas("sw-a", "sw-b"))
    inventory.visibility_answer = httpx.Response(500)
    async with _client(lab.ONE) as client:
        resp = await _export(client, "json")
    assert (resp.status_code, resp.json()) == (503, {"detail": VISIBILITY_DETAIL})
    assert inventory.asked == []
    async with _client(lab.ADMIN) as client:
        assert (await _export(client, "json")).status_code == 200


async def test_an_export_holds_no_connection_while_it_asks_inventory(inventory):
    """Neither read of inventory is made with a pooled database connection held."""
    await lab.store(TestSessionLocal, "Lab", lab.ONE, lab.pair_canvas("sw-a", "sw-b"))
    held = {"now": 0, "ever": 0}
    seen: list[int] = []

    def checkout(*_args):
        held["now"] += 1
        held["ever"] += 1

    def checkin(*_args):
        held["now"] -= 1

    real = device_types.call_service

    async def watched(*args, **kwargs):
        seen.append(held["now"])
        return await real(*args, **kwargs)

    pool = test_engine.sync_engine.pool
    event.listen(pool, "checkout", checkout)
    event.listen(pool, "checkin", checkin)
    try:
        with (
            patch("app.services.device_types.call_service", new=watched),
            patch("app.services.visible_devices.call_service", new=watched),
        ):
            async with _client(lab.ONE) as client:
                resp = await _export(client, "json")
    finally:
        event.remove(pool, "checkout", checkout)
        event.remove(pool, "checkin", checkin)
    assert resp.status_code == 200
    assert held["ever"] > 0
    assert seen == [0, 0]
