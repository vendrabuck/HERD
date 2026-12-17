"""Shared links (ADR 0019 phase 1): BB-SHARE-1 to BB-SHARE-4 and the protected-ports
read (BB-PROT-1), through the service API.

Inventory and execution are stood in for by one ``httpx.MockTransport`` installed
with ``internal_client_lifespan``, so the real ``call_service`` builds each request.
"""

from __future__ import annotations

import json
import uuid
from contextlib import asynccontextmanager

import httpx
import pytest
from app.config import settings
from app.database import Base, get_db
from app.dependencies import get_current_user_payload, require_admin
from app.main import app
from app.models.connection import Connection
from app.models.fork import ForkConnection, ForkVersion, ReservationFork
from app.services import link_sharing
from app.services.connection_service import BULK_SHARED_REFUSAL
from herd_common.internal_client import internal_client_lifespan
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

ADMIN = {"sub": str(uuid.uuid4()), "username": "admin", "role": "admin"}
USER = {"sub": str(uuid.uuid4()), "username": "viewer", "role": "user"}
TOKEN = "test-internal-token"

L1 = "Layer 1 Switch"
L2 = "Layer 2 Switch"
L3 = "Layer 3 Switch"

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
def _settings(monkeypatch):
    monkeypatch.setattr(settings, "enforce_device_group_boundaries", False)
    monkeypatch.setattr(settings, "internal_api_token", TOKEN)


@pytest.fixture
async def client():
    app.dependency_overrides[get_current_user_payload] = lambda: ADMIN
    app.dependency_overrides[require_admin] = lambda: ADMIN
    app.dependency_overrides[get_db] = _override_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


class Upstreams:
    """Inventory's device batch and execution's unreleased-ports read, scripted."""

    def __init__(self) -> None:
        self.types: dict[uuid.UUID, str | None] = {}
        self.held: list[dict] = []
        self.inventory_status = 200
        self.execution_status = 200
        self.execution_body: object | None = None
        self.execution_raises = False
        self.inventory_calls: list[list[str]] = []
        self.execution_calls: list[list[dict]] = []

    def device(self, kind: str | None) -> uuid.UUID:
        device_id = uuid.uuid4()
        self.types[device_id] = kind
        return device_id

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        assert request.headers["X-Internal-Token"] == TOKEN
        if request.url.path == "/internal/devices/batch":
            assert request.url.host == "inventory"
            self.inventory_calls.append(body["device_ids"])
            if self.inventory_status != 200:
                return httpx.Response(self.inventory_status, json={"detail": "x"})
            answer = [
                {"id": d, "name": "n", "connection_type": self.types[uuid.UUID(d)], "status": "x"}
                for d in body["device_ids"]
                if uuid.UUID(d) in self.types
            ]
            return httpx.Response(200, json=answer)
        if request.url.path == "/internal/wiring/unreleased-ports":
            assert request.url.host == "execution"
            self.execution_calls.append(body["ports"])
            if self.execution_raises:
                raise httpx.ConnectError("down", request=request)
            if self.execution_status != 200:
                return httpx.Response(self.execution_status, json={"detail": "x"})
            if self.execution_body is not None:
                return httpx.Response(200, json=self.execution_body)
            return httpx.Response(200, json={"held": self.held})
        raise AssertionError(f"unexpected call {request.url}")


@pytest.fixture
async def upstreams():
    fake = Upstreams()
    async with internal_client_lifespan(transport=httpx.MockTransport(fake.handler)):
        yield fake


async def _cable(da, pa, db_dev, pb, sharing="exclusive") -> uuid.UUID:
    async with TestSessionLocal() as db:
        conn = Connection(
            device_a_id=da,
            port_a=pa,
            device_b_id=db_dev,
            port_b=pb,
            created_by="seed",
            sharing=sharing,
        )
        db.add(conn)
        await db.commit()
        return conn.id


async def _sharing_of() -> dict[uuid.UUID, str]:
    async with TestSessionLocal() as db:
        rows = (await db.execute(select(Connection.id, Connection.sharing))).all()
    return dict(rows)


async def _patch(client, cid, sharing: str, ids: list[uuid.UUID] | None = None):
    """PATCH a connection's sharing, naming as the chain ``ids``, or by default every
    cable recorded (the chain of every test that does not name one)."""
    if ids is None:
        async with TestSessionLocal() as db:
            ids = list((await db.execute(select(Connection.id))).scalars().all())
    return await client.patch(
        f"/connections/{cid}",
        json={"sharing": sharing, "connection_ids": [str(i) for i in ids]},
    )


async def _fork_using(rid: uuid.UUID, da, pa, db_dev, pb, status="ACTIVE") -> None:
    async with TestSessionLocal() as db:
        fork = ReservationFork(reservation_id=rid, status=status)
        db.add(fork)
        await db.flush()
        db.add(ForkVersion(fork_id=fork.id, version_number=1))
        db.add(
            ForkConnection(
                fork_id=fork.id,
                device_a_id=da,
                port_a=pa,
                device_b_id=db_dev,
                port_b=pb,
                layer="L1",
                created_by="system",
            )
        )
        await db.commit()


# --- the create surface stays as it was for a caller that omits the field ---


async def test_create_without_sharing_is_exclusive_and_calls_nothing(client, upstreams):
    resp = await client.post(
        "/connections",
        json={
            "device_a_id": str(uuid.uuid4()),
            "port_a": "eth1",
            "device_b_id": str(uuid.uuid4()),
            "port_b": "eth2",
        },
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["sharing"] == "exclusive"
    assert upstreams.inventory_calls == [] and upstreams.execution_calls == []


async def test_existing_rows_read_exclusive(client):
    await _cable(uuid.uuid4(), "a", uuid.uuid4(), "b")
    resp = await client.get("/connections")
    assert [item["sharing"] for item in resp.json()["items"]] == ["exclusive"]


# --- BB-SHARE-2: the chain and its refusals ---


async def test_switch_to_switch_cable_is_shared(client, upstreams):
    s1, s2 = upstreams.device(L2), upstreams.device(L2)
    cid = await _cable(s1, "uplink1", s2, "uplink2")
    resp = await _patch(client, cid, "shared")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["sharing"] == "shared"
    assert body["modified_by"] == "admin"
    assert body["updated_at"] is not None
    expected_ports = sorted(
        [{"device_id": str(s1), "port": "uplink1"}, {"device_id": str(s2), "port": "uplink2"}],
        key=lambda p: (p["device_id"], p["port"]),
    )
    assert upstreams.execution_calls == [expected_ports]


async def test_chain_through_a_patch_panel_is_shared_together(client, upstreams):
    s1, panel, s2 = upstreams.device(L2), upstreams.device(None), upstreams.device(L2)
    first = await _cable(s1, "up", panel, "f1")
    second = await _cable(panel, "r1", s2, "up")
    resp = await _patch(client, first, "shared")
    assert resp.status_code == 200, resp.text
    assert await _sharing_of() == {first: "shared", second: "shared"}
    [asked] = upstreams.execution_calls
    assert {(p["device_id"], p["port"]) for p in asked} == {
        (str(s1), "up"),
        (str(panel), "f1"),
        (str(panel), "r1"),
        (str(s2), "up"),
    }
    assert asked == sorted(asked, key=lambda p: (p["device_id"], p["port"]))


async def test_server_on_the_panel_refuses_422_and_writes_nothing(client, upstreams):
    s1, panel, s2 = upstreams.device(L2), upstreams.device(None), upstreams.device(L2)
    server = upstreams.device("Server")
    first = await _cable(s1, "up", panel, "f1")
    await _cable(panel, "r1", s2, "up")
    await _cable(panel, "f2", server, "eth0")
    resp = await _patch(client, first, "shared")
    assert resp.status_code == 422
    assert resp.json()["detail"] == {
        "error": "sharing_not_switch_to_switch",
        "message": link_sharing.NOT_SWITCH_TO_SWITCH_MESSAGE,
        "device_ids": [str(server)],
    }
    assert set((await _sharing_of()).values()) == {"exclusive"}
    assert upstreams.execution_calls == []


async def test_layer1_channel_refuses_422(client, upstreams):
    s1, oxc = upstreams.device(L2), upstreams.device(L1)
    cid = await _cable(s1, "up", oxc, "1")
    resp = await _patch(client, cid, "shared")
    assert resp.status_code == 422
    assert resp.json()["detail"] == {
        "error": "sharing_layer1_channel",
        "message": "A Layer 1 channel cannot be shared",
        "device_ids": [str(oxc)],
    }


async def test_layer3_switch_end_refuses_422(client, upstreams):
    s1, r1 = upstreams.device(L2), upstreams.device(L3)
    cid = await _cable(s1, "up", r1, "up")
    resp = await _patch(client, cid, "shared")
    assert resp.status_code == 422
    assert resp.json()["detail"]["error"] == "sharing_not_switch_to_switch"
    assert resp.json()["detail"]["device_ids"] == [str(r1)]


async def test_device_unknown_to_inventory_refuses_422(client, upstreams):
    s1, ghost = upstreams.device(L2), uuid.uuid4()
    cid = await _cable(s1, "up", ghost, "up")
    resp = await _patch(client, cid, "shared")
    assert resp.status_code == 422
    assert resp.json()["detail"]["device_ids"] == [str(ghost)]


async def test_one_switch_looped_through_a_panel_refuses_422(client, upstreams):
    s1, panel = upstreams.device(L2), upstreams.device(None)
    cid = await _cable(s1, "p1", panel, "f1")
    await _cable(panel, "r1", s1, "p2")
    resp = await _patch(client, cid, "shared")
    assert resp.status_code == 422
    assert resp.json()["detail"] == {
        "error": "sharing_not_switch_to_switch",
        "message": link_sharing.NOT_SWITCH_TO_SWITCH_MESSAGE,
        "device_ids": [str(s1)],
    }


async def test_chain_over_the_cable_cap_refuses_422(client, upstreams):
    s1, panel = upstreams.device(L2), upstreams.device(None)
    first = await _cable(s1, "p0", panel, "f0")
    for index in range(1, link_sharing.SHARING_CHAIN_MAX_CABLES + 1):
        await _cable(s1, f"p{index}", panel, f"f{index}")
    resp = await _patch(client, first, "shared", [first])
    assert resp.status_code == 422
    assert resp.json()["detail"] == {
        "error": "sharing_chain_too_long",
        "message": "The chain holds more than 100 cables",
    }


async def test_chain_at_the_cable_cap_is_accepted(client, upstreams):
    s1, panel, s2 = upstreams.device(L2), upstreams.device(None), upstreams.device(L2)
    first = await _cable(s1, "p0", panel, "f0")
    for index in range(1, link_sharing.SHARING_CHAIN_MAX_CABLES - 1):
        await _cable(s1, f"p{index}", panel, f"f{index}")
    await _cable(panel, "r", s2, "up")
    resp = await _patch(client, first, "shared")
    assert resp.status_code == 200, resp.text
    # 200 ports, asked UNRELEASED_PORTS_CHUNK (40) at a time.
    assert [len(call) for call in upstreams.execution_calls] == [40] * 5


async def test_inventory_unavailable_is_503_and_writes_nothing(client, upstreams):
    s1, s2 = upstreams.device(L2), upstreams.device(L2)
    cid = await _cable(s1, "a", s2, "b")
    upstreams.inventory_status = 500
    resp = await _patch(client, cid, "shared")
    assert resp.status_code == 503
    assert resp.json()["detail"] == link_sharing.INVENTORY_UNAVAILABLE_DETAIL
    assert await _sharing_of() == {cid: "exclusive"}


@pytest.mark.parametrize(
    "setup",
    [
        "status_500",
        "connect_error",
        "not_a_dict",
        "held_not_a_list",
        "bad_layer",
        "port_not_asked",
        "bad_reservation_id",
    ],
)
async def test_execution_without_a_usable_answer_is_503(client, upstreams, setup):
    s1, s2 = upstreams.device(L2), upstreams.device(L2)
    cid = await _cable(s1, "a", s2, "b")
    entry = {"device_id": str(s1), "port": "a", "reservation_id": str(uuid.uuid4()), "layer": "L2"}
    if setup == "status_500":
        upstreams.execution_status = 500
    elif setup == "connect_error":
        upstreams.execution_raises = True
    elif setup == "not_a_dict":
        upstreams.execution_body = []
    elif setup == "held_not_a_list":
        upstreams.execution_body = {"held": None}
    elif setup == "bad_layer":
        upstreams.execution_body = {"held": [{**entry, "layer": "L4"}]}
    elif setup == "port_not_asked":
        upstreams.execution_body = {"held": [{**entry, "port": "zz"}]}
    elif setup == "bad_reservation_id":
        upstreams.execution_body = {"held": [{**entry, "reservation_id": "nope"}]}
    resp = await _patch(client, cid, "shared")
    assert resp.status_code == 503
    assert resp.json()["detail"] == link_sharing.EXECUTION_UNAVAILABLE_DETAIL
    assert await _sharing_of() == {cid: "exclusive"}


async def test_unreleased_wiring_row_refuses_409_with_the_rows(client, upstreams):
    s1, s2 = upstreams.device(L2), upstreams.device(L2)
    cid = await _cable(s1, "a", s2, "b")
    r1, r2 = str(uuid.uuid4()), str(uuid.uuid4())
    upstreams.held = [
        {"device_id": str(s2), "port": "b", "reservation_id": r1, "layer": "L2"},
        {"device_id": str(s1), "port": "a", "reservation_id": r2, "layer": "L1"},
    ]
    resp = await _patch(client, cid, "shared")
    assert resp.status_code == 409
    assert resp.json()["detail"] == {
        "error": "sharing_ports_wired",
        "message": link_sharing.PORTS_WIRED_MESSAGE,
        "held": sorted(upstreams.held, key=lambda h: (h["device_id"], h["port"], h["layer"])),
    }
    assert await _sharing_of() == {cid: "exclusive"}


async def test_already_shared_chain_is_a_no_op_with_no_execution_call(client, upstreams):
    s1, s2 = upstreams.device(L2), upstreams.device(L2)
    cid = await _cable(s1, "a", s2, "b", sharing="shared")
    resp = await _patch(client, cid, "shared")
    assert resp.status_code == 200
    assert resp.json()["modified_by"] is None
    assert upstreams.execution_calls == []


async def test_chain_that_changes_under_the_lock_refuses_409(client, upstreams, monkeypatch):
    s1, panel, s2 = upstreams.device(L2), upstreams.device(None), upstreams.device(L2)
    first = await _cable(s1, "up", panel, "f1")
    await _cable(panel, "r1", s2, "up")

    async def lock_then_add_a_cable(db, ports):
        db.add(
            Connection(device_a_id=panel, port_a="f9", device_b_id=s2, port_b="x", created_by="t")
        )
        await db.flush()

    monkeypatch.setattr(link_sharing, "lock_port_keys", lock_then_add_a_cable)
    resp = await _patch(client, first, "shared")
    assert resp.status_code == 409
    assert resp.json()["detail"] == {
        "error": "sharing_chain_changed",
        "message": link_sharing.CHAIN_CHANGED_MESSAGE,
    }
    assert set((await _sharing_of()).values()) == {"exclusive"}


# --- BB-SHARE-4: back to exclusive ---


async def test_exclusive_refused_409_while_two_active_forks_use_it(client, upstreams):
    s1, panel, s2 = upstreams.device(L2), upstreams.device(None), upstreams.device(L2)
    first = await _cable(s1, "up", panel, "f1", sharing="shared")
    second = await _cable(panel, "r1", s2, "up", sharing="shared")
    r1, r2 = uuid.uuid4(), uuid.uuid4()
    await _fork_using(r1, s1, "up", panel, "f1")
    await _fork_using(r2, s2, "up", panel, "r1")  # the other cable, the other way round
    await _fork_using(uuid.uuid4(), s1, "up", panel, "f1", status="ARCHIVED")
    resp = await _patch(client, second, "exclusive")
    assert resp.status_code == 409
    assert resp.json()["detail"] == {
        "error": "shared_link_in_use",
        "message": link_sharing.LINK_IN_USE_MESSAGE,
        "reservation_ids": sorted([str(r1), str(r2)]),
    }
    assert await _sharing_of() == {first: "shared", second: "shared"}


async def test_exclusive_allowed_with_one_active_fork_and_changes_the_chain(client, upstreams):
    s1, panel, s2 = upstreams.device(L2), upstreams.device(None), upstreams.device(L2)
    first = await _cable(s1, "up", panel, "f1", sharing="shared")
    second = await _cable(panel, "r1", s2, "up", sharing="shared")
    await _fork_using(uuid.uuid4(), s1, "up", panel, "f1")
    await _fork_using(uuid.uuid4(), s1, "up", panel, "f1", status="ARCHIVED")
    resp = await _patch(client, first, "exclusive")
    assert resp.status_code == 200, resp.text
    assert await _sharing_of() == {first: "exclusive", second: "exclusive"}
    assert upstreams.execution_calls == []


# --- the update surface ---


async def test_patch_unknown_connection_is_404(client, upstreams):
    resp = await client.patch(
        f"/connections/{uuid.uuid4()}",
        json={"sharing": "shared", "connection_ids": [str(uuid.uuid4())]},
    )
    assert resp.status_code == 404
    assert resp.json()["detail"] == "Connection not found"


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"sharing": "public"},
        {"sharing": "shared", "notes": "x"},
        {"sharing": None},
        {"sharing": "shared"},
        {"sharing": "shared", "connection_ids": []},
        {"sharing": "shared", "connection_ids": ["nope"]},
        {"sharing": "shared", "connection_ids": [str(uuid.uuid4()) for _ in range(101)]},
    ],
)
async def test_patch_bad_body_is_422(client, upstreams, body):
    cid = await _cable(uuid.uuid4(), "a", uuid.uuid4(), "b")
    resp = await client.patch(f"/connections/{cid}", json=body)
    assert resp.status_code == 422


async def test_patch_is_admin_only():
    app.dependency_overrides[get_current_user_payload] = lambda: USER
    app.dependency_overrides[get_db] = _override_get_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            cid = await _cable(uuid.uuid4(), "a", uuid.uuid4(), "b")
            resp = await ac.patch(
                f"/connections/{cid}", json={"sharing": "shared", "connection_ids": [str(cid)]}
            )
            chain = await ac.get(f"/connections/{cid}/sharing-chain")
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 403
    assert chain.status_code == 403


# --- a shared create, and bulk ---


async def test_create_shared_checks_and_shares_the_chain(client, upstreams):
    s1, panel, s2 = upstreams.device(L2), upstreams.device(None), upstreams.device(L2)
    existing = await _cable(panel, "r1", s2, "up")
    resp = await client.post(
        "/connections",
        json={
            "device_a_id": str(s1),
            "port_a": "up",
            "device_b_id": str(panel),
            "port_b": "f1",
            "sharing": "shared",
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["sharing"] == "shared"
    assert body["modified_by"] is None
    new_id = uuid.UUID(body["id"])
    assert await _sharing_of() == {new_id: "shared", existing: "shared"}
    async with TestSessionLocal() as db:
        assert (await db.get(Connection, existing)).modified_by == "admin"
    assert len(upstreams.execution_calls) == 1


async def test_create_shared_refused_writes_no_row(client, upstreams):
    s1, server = upstreams.device(L2), upstreams.device("Server")
    resp = await client.post(
        "/connections",
        json={
            "device_a_id": str(s1),
            "port_a": "up",
            "device_b_id": str(server),
            "port_b": "eth0",
            "sharing": "shared",
        },
    )
    assert resp.status_code == 422
    assert resp.json()["detail"]["error"] == "sharing_not_switch_to_switch"
    assert await _sharing_of() == {}


async def test_create_shared_with_wired_port_refused_409_writes_no_row(client, upstreams):
    s1, s2 = upstreams.device(L2), upstreams.device(L2)
    upstreams.held = [
        {"device_id": str(s1), "port": "up", "reservation_id": str(uuid.uuid4()), "layer": "L2"}
    ]
    resp = await client.post(
        "/connections",
        json={
            "device_a_id": str(s1),
            "port_a": "up",
            "device_b_id": str(s2),
            "port_b": "up",
            "sharing": "shared",
        },
    )
    assert resp.status_code == 409
    assert await _sharing_of() == {}


async def test_bulk_rejects_a_shared_row_and_creates_the_others(client, upstreams):
    row = {"device_a_id": str(uuid.uuid4()), "port_a": "a", "device_b_id": str(uuid.uuid4())}
    resp = await client.post(
        "/connections/bulk",
        json={"items": [{**row, "port_b": "b"}, {**row, "port_b": "c", "sharing": "shared"}]},
    )
    assert resp.status_code == 200
    report = resp.json()
    assert report["created"] == 1 and report["rejected"] == 1
    assert report["rows"][1] == {
        "index": 1,
        "status": "rejected",
        "connection_id": None,
        "error": BULK_SHARED_REFUSAL,
    }
    assert upstreams.execution_calls == []


# --- the PATCH names the chain it expects; live claims refuse a change to shared ---


async def test_patch_naming_another_chain_refuses_409_and_writes_nothing(client, upstreams):
    s1, panel, s2 = upstreams.device(L2), upstreams.device(None), upstreams.device(L2)
    first = await _cable(s1, "up", panel, "f1")
    second = await _cable(panel, "r1", s2, "up")
    resp = await _patch(client, first, "shared", [first])
    assert resp.status_code == 409
    assert resp.json()["detail"] == {
        "error": "sharing_chain_differs",
        "message": link_sharing.CHAIN_DIFFERS_MESSAGE,
        "connection_ids": sorted([str(first), str(second)]),
    }
    assert set((await _sharing_of()).values()) == {"exclusive"}
    assert upstreams.execution_calls == []
    # The same chain named in another order is the chain.
    ok = await _patch(client, first, "shared", sorted([first, second], key=str, reverse=True))
    assert ok.status_code == 200, ok.text


async def test_share_refused_409_while_an_active_fork_wires_a_port_of_the_chain(client, upstreams):
    """Review 2097 finding 5: a live reservation's hop or claim on a port the change
    would share refuses it, checked under the keys; an archived fork, or an active one
    on another port of the same switch, does not."""
    s1, s2 = upstreams.device(L2), upstreams.device(L2)
    cid = await _cable(s1, "a", s2, "b")
    live = uuid.uuid4()
    await _fork_using(live, s2, "b", uuid.uuid4(), "x")
    await _fork_using(uuid.uuid4(), s1, "a", s2, "b", status="ARCHIVED")
    await _fork_using(uuid.uuid4(), s1, "other", uuid.uuid4(), "y")
    resp = await _patch(client, cid, "shared", [cid])
    assert resp.status_code == 409
    assert resp.json()["detail"] == {
        "error": "sharing_ports_claimed",
        "message": link_sharing.PORTS_CLAIMED_MESSAGE,
        "reservation_ids": [str(live)],
    }
    assert await _sharing_of() == {cid: "exclusive"}


async def test_shared_create_is_not_written_while_execution_is_asked(
    client, upstreams, monkeypatch
):
    """The new cable joins the session only after every check, so no row of it is held
    while inventory and execution answer."""
    s1, s2 = upstreams.device(L2), upstreams.device(L2)
    rows_seen: list[int] = []
    real = link_sharing.fetch_unreleased_ports

    async def _counting(ports):
        async with TestSessionLocal() as db:
            rows_seen.append(len((await db.execute(select(Connection.id))).all()))
        return await real(ports)

    monkeypatch.setattr(link_sharing, "fetch_unreleased_ports", _counting)
    resp = await client.post(
        "/connections",
        json={
            "device_a_id": str(s1),
            "port_a": "up",
            "device_b_id": str(s2),
            "port_b": "up",
            "sharing": "shared",
        },
    )
    assert resp.status_code == 201, resp.text
    assert rows_seen == [0]
    assert await _sharing_of() == {uuid.UUID(resp.json()["id"]): "shared"}


# --- no write leaves a chain half shared ---


async def _shared_panel_chain(upstreams):
    s1, panel, s2 = upstreams.device(L2), upstreams.device(None), upstreams.device(L2)
    first = await _cable(s1, "up", panel, "f1", sharing="shared")
    second = await _cable(panel, "r1", s2, "up", sharing="shared")
    return s1, panel, s2, first, second


def _row(a, pa, b, pb) -> dict:
    return {"device_a_id": str(a), "port_a": pa, "device_b_id": str(b), "port_b": pb}


async def test_an_exclusive_cable_at_a_shared_panel_is_refused_409(client, upstreams):
    s1, panel, _s2, first, second = await _shared_panel_chain(upstreams)
    server = upstreams.device("Server")
    resp = await client.post("/connections", json=_row(panel, "f2", server, "eth0"))
    assert resp.status_code == 409
    assert resp.json()["detail"] == {
        "error": "sharing_chain_joined",
        "message": link_sharing.JOINS_SHARED_CHAIN_MESSAGE,
    }
    assert await _sharing_of() == {first: "shared", second: "shared"}
    assert upstreams.inventory_calls == [[str(panel)]]
    # At the switch, which has a driver, the walk stops: the cable is accepted.
    upstreams.inventory_calls.clear()
    ok = await client.post("/connections", json=_row(s1, "p9", server, "eth1"))
    assert ok.status_code == 201, ok.text
    assert ok.json()["sharing"] == "exclusive"
    assert upstreams.inventory_calls == [[str(s1)]]


async def test_bulk_rejects_a_row_that_joins_a_shared_chain(client, upstreams):
    s1, panel, _s2, _first, _second = await _shared_panel_chain(upstreams)
    server = upstreams.device("Server")
    resp = await client.post(
        "/connections/bulk",
        json={
            "items": [
                _row(panel, "f2", server, "eth0"),
                _row(s1, "p9", server, "eth1"),
                _row(uuid.uuid4(), "a", uuid.uuid4(), "b"),
            ]
        },
    )
    assert resp.status_code == 200, resp.text
    report = resp.json()
    assert report["created"] == 2 and report["rejected"] == 1
    assert report["rows"][0] == {
        "index": 0,
        "status": "rejected",
        "connection_id": None,
        "error": link_sharing.JOINS_SHARED_CHAIN_MESSAGE,
    }
    assert [row["status"] for row in report["rows"]] == ["rejected", "created", "created"]
    assert len(upstreams.inventory_calls) == 1  # one read for the whole batch


async def test_bulk_with_inventory_down_at_a_shared_end_is_503_and_creates_nothing(
    client, upstreams
):
    _s1, panel, _s2, first, second = await _shared_panel_chain(upstreams)
    upstreams.inventory_status = 500
    resp = await client.post(
        "/connections/bulk",
        json={
            "items": [
                _row(panel, "f2", uuid.uuid4(), "eth0"),
                _row(uuid.uuid4(), "a", uuid.uuid4(), "b"),
            ]
        },
    )
    assert resp.status_code == 503
    assert resp.json()["detail"] == link_sharing.INVENTORY_UNAVAILABLE_DETAIL
    assert set(await _sharing_of()) == {first, second}


async def test_delete_of_a_shared_cable_in_a_longer_chain_is_refused_409(client, upstreams):
    _s1, _panel, _s2, first, second = await _shared_panel_chain(upstreams)
    resp = await client.delete(f"/connections/{first}")
    assert resp.status_code == 409
    assert resp.json()["detail"] == {
        "error": "shared_chain_delete",
        "message": link_sharing.SHARED_CHAIN_DELETE_MESSAGE,
    }
    assert set(await _sharing_of()) == {first, second}
    # Made exclusive first, the chain's cables delete one by one.
    assert (await _patch(client, first, "exclusive")).status_code == 200
    assert (await client.delete(f"/connections/{first}")).status_code == 204


async def test_delete_of_a_lone_shared_trunk_and_of_an_exclusive_cable(client, upstreams):
    s1, s2 = upstreams.device(L2), upstreams.device(L2)
    trunk = await _cable(s1, "t1", s2, "t1", sharing="shared")
    plain = await _cable(uuid.uuid4(), "a", uuid.uuid4(), "b")
    assert (await client.delete(f"/connections/{plain}")).status_code == 204
    assert upstreams.inventory_calls == []  # an exclusive delete asks nothing
    assert (await client.delete(f"/connections/{trunk}")).status_code == 204
    assert upstreams.inventory_calls == [sorted([str(s1), str(s2)])]
    assert await _sharing_of() == {}


async def test_a_device_inventory_does_not_know_ends_the_chain_and_its_cable_deletes(
    client, upstreams
):
    """Review m7: a device inventory no longer answers (its template or driver changed
    under a shared chain) is not driverless. The walk ends at it, so the chain of
    s1-gone is that cable alone, and the cable's delete is allowed, which is how an
    admin gets out of such a chain; the other cable at the device is untouched."""
    s1, s2 = upstreams.device(L2), upstreams.device(L2)
    gone = uuid.uuid4()  # inventory leaves it out of every answer
    first = await _cable(s1, "up", gone, "f1", sharing="shared")
    other = await _cable(gone, "r1", s2, "up", sharing="shared")
    chain = await client.get(f"/connections/{first}/sharing-chain")
    assert chain.status_code == 200, chain.text
    assert chain.json()["connection_ids"] == [str(first)]
    assert sorted(chain.json()["end_device_ids"]) == sorted([str(s1), str(gone)])
    resp = await client.delete(f"/connections/{first}")
    assert resp.status_code == 204, resp.text
    assert await _sharing_of() == {other: "shared"}


async def test_delete_of_a_shared_cable_with_inventory_down_is_503(client, upstreams):
    s1, s2 = upstreams.device(L2), upstreams.device(L2)
    trunk = await _cable(s1, "t1", s2, "t1", sharing="shared")
    upstreams.inventory_status = 500
    resp = await client.delete(f"/connections/{trunk}")
    assert resp.status_code == 503
    assert resp.json()["detail"] == link_sharing.INVENTORY_UNAVAILABLE_DETAIL
    assert await _sharing_of() == {trunk: "shared"}


async def test_a_create_whose_chain_changes_under_the_key_is_refused_409(
    client, upstreams, monkeypatch
):
    """A sharing change committed between the create's first read and its read under
    the key (simulated here, where SQLite takes no key) refuses the create."""
    s1, panel, s2 = upstreams.device(L2), upstreams.device(None), upstreams.device(L2)
    await _cable(s1, "up", panel, "f1")

    async def _a_share_lands(db):
        await db.execute(update(Connection).values(sharing="shared"))

    monkeypatch.setattr(link_sharing, "lock_sharing_writes", _a_share_lands)
    resp = await client.post("/connections", json=_row(panel, "f2", s2, "x"))
    assert resp.status_code == 409
    assert resp.json()["detail"] == {
        "error": "sharing_chain_changed",
        "message": link_sharing.CHAIN_CHANGED_MESSAGE,
    }
    assert len(await _sharing_of()) == 1


@pytest.mark.parametrize("meanwhile", ["shared", "deleted"])
async def test_a_delete_whose_cable_changes_under_the_key_is_refused(
    client, upstreams, monkeypatch, meanwhile
):
    cid = await _cable(uuid.uuid4(), "a", uuid.uuid4(), "b")

    async def _change_lands(db):
        if meanwhile == "shared":
            await db.execute(update(Connection).values(sharing="shared"))
        else:
            await db.execute(delete(Connection).where(Connection.id == cid))

    monkeypatch.setattr(link_sharing, "lock_sharing_writes", _change_lands)
    resp = await client.delete(f"/connections/{cid}")
    if meanwhile == "shared":
        assert resp.status_code == 409
        assert resp.json()["detail"]["error"] == "sharing_chain_changed"
    else:
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Connection not found"


# --- the read for the Connections page ---


async def test_sharing_chain_read_names_the_chain_and_the_verdict(client, upstreams):
    s1, panel, s2 = upstreams.device(L2), upstreams.device(None), upstreams.device(L2)
    first = await _cable(s1, "up", panel, "f1")
    second = await _cable(panel, "r1", s2, "up")
    resp = await client.get(f"/connections/{second}/sharing-chain")
    assert resp.status_code == 200
    assert resp.json() == {
        "connection_ids": sorted([str(first), str(second)]),
        "end_device_ids": sorted([str(s1), str(s2)]),
        "shareable": True,
        "refusal": None,
    }
    assert upstreams.execution_calls == []
    server = upstreams.device("Server")
    await _cable(panel, "f2", server, "eth0")
    resp = await client.get(f"/connections/{second}/sharing-chain")
    assert resp.json()["shareable"] is False
    assert resp.json()["refusal"]["device_ids"] == [str(server)]


async def test_sharing_chain_read_unknown_404_and_inventory_down_503(client, upstreams):
    assert (await client.get(f"/connections/{uuid.uuid4()}/sharing-chain")).status_code == 404
    cid = await _cable(uuid.uuid4(), "a", uuid.uuid4(), "b")
    upstreams.inventory_status = 502
    resp = await client.get(f"/connections/{cid}/sharing-chain")
    assert resp.status_code == 503
    assert resp.json()["detail"] == link_sharing.INVENTORY_UNAVAILABLE_DETAIL


# --- BB-SHARE-1: a shared port is never claimed ---


def _canvas(a: uuid.UUID, b: uuid.UUID) -> dict:
    return {
        "nodes": [
            {"id": "n0", "data": {"device": {"id": str(a)}}},
            {"id": "n1", "data": {"device": {"id": str(b)}}},
        ],
        "edges": [{"id": "e0", "source": "n0", "target": "n1"}],
    }


async def _save(client, rid: uuid.UUID, a: uuid.UUID, b: uuid.UUID):
    hdr = {"X-Internal-Token": TOKEN}
    await client.post(
        "/internal/forks", json={"reservation_id": str(rid), "member_device_ids": []}, headers=hdr
    )
    return await client.post(
        f"/internal/forks/{rid}/save",
        json={"canvas_data": _canvas(a, b), "member_device_ids": [str(a), str(b)]},
        headers=hdr,
    )


@pytest.mark.parametrize("sharing,second_status", [("shared", 200), ("exclusive", 409)])
async def test_two_forks_wire_one_trunk_only_when_shared(client, sharing, second_status):
    s1, s2 = uuid.uuid4(), uuid.uuid4()
    await _cable(s1, "up", s2, "up", sharing=sharing)
    first = await _save(client, uuid.uuid4(), s1, s2)
    assert first.status_code == 200, first.text
    second = await _save(client, uuid.uuid4(), s1, s2)
    assert second.status_code == second_status, second.text


# --- GET /internal/protected-ports (the contract with execution) ---


@asynccontextmanager
async def _internal_client():
    app.dependency_overrides[get_db] = _override_get_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            yield ac
    finally:
        app.dependency_overrides.clear()


async def test_protected_ports_one_entry_per_id_in_asked_order_ports_sorted():
    s1, s2, s3, quiet = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _cable(s1, "up2", s2, "up", sharing="shared")
    await _cable(s3, "x", s1, "up10", sharing="shared")
    await _cable(s1, "eth1", s2, "eth1")  # exclusive: not protected
    await _cable(s1, "up2", s3, "y", sharing="shared")  # a second shared cable on up2
    async with _internal_client() as ac:
        resp = await ac.get(
            "/internal/protected-ports",
            params=[("device_id", str(d)) for d in (s2, s1, quiet, s2)],
            headers={"X-Internal-Token": TOKEN},
        )
    assert resp.status_code == 200
    assert resp.json() == {
        "devices": [
            {"device_id": str(s2), "ports": ["up"]},
            {"device_id": str(s1), "ports": ["up10", "up2"]},
            {"device_id": str(quiet), "ports": []},
        ]
    }


async def test_protected_ports_loopback_names_both_ports():
    s1 = uuid.uuid4()
    await _cable(s1, "b", s1, "a", sharing="shared")
    async with _internal_client() as ac:
        resp = await ac.get(
            "/internal/protected-ports",
            params={"device_id": str(s1)},
            headers={"X-Internal-Token": TOKEN},
        )
    assert resp.json() == {"devices": [{"device_id": str(s1), "ports": ["a", "b"]}]}


@pytest.mark.parametrize("count,status", [(0, 422), (1, 200), (100, 200), (101, 422)])
async def test_protected_ports_takes_1_to_100_ids(count, status):
    async with _internal_client() as ac:
        resp = await ac.get(
            "/internal/protected-ports",
            params=[("device_id", str(uuid.uuid4())) for _ in range(count)],
            headers={"X-Internal-Token": TOKEN},
        )
    assert resp.status_code == status, resp.text


async def test_protected_ports_token():
    params = {"device_id": str(uuid.uuid4())}
    async with _internal_client() as ac:
        wrong = await ac.get(
            "/internal/protected-ports", params=params, headers={"X-Internal-Token": "nope"}
        )
        missing = await ac.get("/internal/protected-ports", params=params)
        bad_id = await ac.get(
            "/internal/protected-ports",
            params={"device_id": "not-a-uuid"},
            headers={"X-Internal-Token": TOKEN},
        )
    assert wrong.status_code == 403
    assert wrong.json()["detail"] == "Invalid internal token"
    assert missing.status_code == 422
    assert bad_id.status_code == 422
