"""`GET /{id}/devices/{device_id}/cable-peer-names` and its reads (issue #2141, RES-VIEW-9).

The route names the switches at the far ends of one reservation device's cables for the
reservation's owner or an admin, while the reservation holds its devices, the far ends
of the cables the caller's own connections read shows them, and only their names. The
two upstream reads are stubbed at the one transport the module uses (`call_service`), so
the tests see exactly what is sent where, and with which credentials.
"""

import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from app.config import settings
from app.database import get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.reservation import Reservation, ReservationStatus, TopologyType
from app.routers.reservations import DEVICE_NOT_IN_RESERVATION, bearer_scheme
from app.services import cable_peer_names
from app.services.cable_peer_names import (
    CONNECTIONS_PAGE_SIZE,
    INVENTORY_BATCH_MAX_IDS,
    PEER_NAMES_DEADLINE_PASSED,
    fetch_cable_peer_names,
)
from herd_common.internal_client import ForwardedAuth, InternalTokenAuth
from httpx import ASGITransport, AsyncClient

from tests._harness import TestSessionLocal, override_bearer, override_get_db

OWNER_ID = str(uuid.uuid4())
OTHER_ID = str(uuid.uuid4())
ADMIN_ID = str(uuid.uuid4())


def _client_as(sub: str, role: str = "user") -> AsyncClient:
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user_payload] = lambda: {
        "sub": sub,
        "username": "u",
        "role": role,
    }
    app.dependency_overrides[bearer_scheme] = override_bearer
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _insert_reservation(
    device_ids: list[str], *, owner: str = OWNER_ID, status=ReservationStatus.ACTIVE
) -> uuid.UUID:
    now = datetime.now(timezone.utc)
    async with TestSessionLocal() as db:
        res = Reservation(
            user_id=uuid.UUID(owner),
            owner_name="owner",
            device_ids=device_ids,
            topology_id=None,
            topology_type=TopologyType.PHYSICAL,
            purpose="test",
            start_time=now - timedelta(hours=1),
            end_time=now + timedelta(hours=2),
            status=status,
        )
        db.add(res)
        await db.commit()
        await db.refresh(res)
        return res.id


def _cable(a: str, b: str) -> dict:
    return {"id": str(uuid.uuid4()), "device_a_id": a, "port_a": "p", "device_b_id": b}


# Inventory's batch entry for a device with this kind carries no `connection_type` key.
NO_KIND_KEY = object()


class Upstream:
    """A stand-in for `call_service`: answers cabling's connections read from `cables`
    (paged as cabling pages them) and inventory's batch from `names`, each device's
    `connection_type` from `kinds` (a `Layer 1 Switch` when not listed); records each
    call."""

    def __init__(self, cables: list[dict], names: dict[str, str]):
        self.cables = cables
        self.names = names
        self.kinds: dict[str, object] = {}
        self.calls: list[dict] = []
        self.connections_answer = None
        self.names_answer = None

    async def __call__(self, base_url, method, path, *, json_body=None, params=None, timeout, auth):
        self.calls.append(
            {
                "base": base_url,
                "method": method,
                "path": path,
                "json": json_body,
                "params": params,
                "auth": auth,
            }
        )
        if path == "/connections":
            if self.connections_answer is not None:
                return self.connections_answer
            skip, limit = params["skip"], params["limit"]
            page = self.cables[skip : skip + limit]
            return httpx.Response(
                200, json={"items": page, "total": len(self.cables), "skip": skip, "limit": limit}
            )
        assert path == "/internal/devices/batch"
        if self.names_answer is not None:
            return self.names_answer
        items = []
        for i in json_body["device_ids"]:
            if i not in self.names:
                continue
            item = {"id": i, "name": self.names[i], "status": "AVAILABLE"}
            kind = self.kinds.get(i, "Layer 1 Switch")
            if kind is not NO_KIND_KEY:
                item["connection_type"] = kind
            items.append(item)
        return httpx.Response(200, json=items)

    def paths(self) -> list[str]:
        return [c["path"] for c in self.calls]


@pytest.fixture
def upstream(monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", "tok")

    def make(cables: list[dict], names: dict[str, str]) -> Upstream:
        fake = Upstream(cables, names)
        monkeypatch.setattr(cable_peer_names, "call_service", fake)
        return fake

    return make


# --- the route: who may ask, about what -------------------------------------


@pytest.mark.asyncio
async def test_the_owner_reads_the_names_of_the_far_ends_and_nothing_else(upstream):
    dut, switch, other = (str(uuid.uuid4()) for _ in range(3))
    fake = upstream(
        [_cable(dut, switch), _cable(other, dut)], {switch: "core-sw", other: "edge-sw"}
    )
    rid = await _insert_reservation([dut])
    async with _client_as(OWNER_ID) as c:
        r = await c.get(f"/{rid}/devices/{dut}/cable-peer-names")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body == {
        "reservation_id": str(rid),
        "device_id": dut,
        "peers": sorted(
            [{"device_id": switch, "name": "core-sw"}, {"device_id": other, "name": "edge-sw"}],
            key=lambda p: p["device_id"],
        ),
    }
    # Only id and name per peer, whatever else inventory answered.
    assert all(set(p) == {"device_id", "name"} for p in body["peers"])
    # The connections read carries the CALLER's token (so cabling applies their
    # visibility), never the internal token; the name read carries the internal token.
    conn_call, names_call = fake.calls
    assert conn_call["path"] == "/connections"
    assert conn_call["params"] == {"device_id": dut, "skip": 0, "limit": CONNECTIONS_PAGE_SIZE}
    assert conn_call["auth"] == ForwardedAuth(authorization="Bearer fake-token")
    assert isinstance(names_call["auth"], InternalTokenAuth)
    assert names_call["auth"].on_behalf_of is None
    assert sorted(names_call["json"]["device_ids"]) == sorted([switch, other])


# Whether the route answers names in each reservation status: only while the
# reservation holds its devices. Every status is listed, so a new one fails
# `test_every_status_is_classified` until it is placed.
NAMES_ANSWERED_IN = {
    ReservationStatus.PENDING: False,
    ReservationStatus.PENDING_PROVISION: True,
    ReservationStatus.ACTIVE: True,
    ReservationStatus.COMPLETED: False,
    ReservationStatus.CANCELLED: False,
    ReservationStatus.FAILED: False,
}


def test_every_status_is_classified():
    assert set(NAMES_ANSWERED_IN) == set(ReservationStatus)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", list(ReservationStatus))
@pytest.mark.parametrize(("sub", "role"), [(OWNER_ID, "user"), (ADMIN_ID, "admin")])
async def test_names_are_answered_only_while_the_reservation_holds_its_devices(
    upstream, status, sub, role
):
    dut, switch = str(uuid.uuid4()), str(uuid.uuid4())
    fake = upstream([_cable(dut, switch)], {switch: "sw"})
    rid = await _insert_reservation([dut], status=status)
    async with _client_as(sub, role) as c:
        r = await c.get(f"/{rid}/devices/{dut}/cable-peer-names")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["reservation_id"] == str(rid)
    assert body["device_id"] == dut
    if NAMES_ANSWERED_IN[status]:
        assert body["peers"] == [{"device_id": switch, "name": "sw"}]
        assert fake.paths() == ["/connections", "/internal/devices/batch"]
    else:
        # No names, and no other service is asked at all.
        assert body["peers"] == []
        assert fake.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [s for s, answered in NAMES_ANSWERED_IN.items() if not answered])
async def test_in_a_status_with_no_names_the_404s_are_unchanged(upstream, status):
    dut, outsider, switch = (str(uuid.uuid4()) for _ in range(3))
    fake = upstream([_cable(dut, switch)], {switch: "sw"})
    rid = await _insert_reservation([dut], status=status)
    async with _client_as(OTHER_ID) as c:
        foreign = await c.get(f"/{rid}/devices/{dut}/cable-peer-names")
    async with _client_as(OWNER_ID) as c:
        not_held = await c.get(f"/{rid}/devices/{outsider}/cable-peer-names")
    assert foreign.status_code == 404
    assert foreign.json() == {"detail": "Reservation not found"}
    assert not_held.status_code == 404
    assert not_held.json() == {"detail": DEVICE_NOT_IN_RESERVATION}
    assert fake.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["admin", "superadmin"])
async def test_an_admin_reads_anyones(upstream, role):
    dut, switch = str(uuid.uuid4()), str(uuid.uuid4())
    upstream([_cable(dut, switch)], {switch: "sw"})
    rid = await _insert_reservation([dut])
    async with _client_as(ADMIN_ID, role) as c:
        r = await c.get(f"/{rid}/devices/{dut}/cable-peer-names")
    assert r.status_code == 200, r.text
    assert r.json()["peers"] == [{"device_id": switch, "name": "sw"}]


@pytest.mark.asyncio
async def test_a_user_who_does_not_own_it_learns_nothing_and_nothing_is_asked(upstream):
    dut, switch = str(uuid.uuid4()), str(uuid.uuid4())
    fake = upstream([_cable(dut, switch)], {switch: "sw"})
    rid = await _insert_reservation([dut])
    async with _client_as(OTHER_ID) as c:
        foreign = await c.get(f"/{rid}/devices/{dut}/cable-peer-names")
        missing = await c.get(f"/{uuid.uuid4()}/devices/{dut}/cable-peer-names")
    # The same 404 for someone else's reservation and for none at all.
    assert foreign.status_code == 404
    assert foreign.json() == {"detail": "Reservation not found"}
    assert missing.status_code == 404
    assert missing.json() == foreign.json()
    assert fake.calls == []


@pytest.mark.asyncio
async def test_a_device_the_reservation_does_not_hold_is_404_and_nothing_is_asked(upstream):
    dut, outsider, switch = (str(uuid.uuid4()) for _ in range(3))
    fake = upstream([_cable(outsider, switch)], {switch: "sw"})
    rid = await _insert_reservation([dut])
    async with _client_as(OWNER_ID) as c:
        r = await c.get(f"/{rid}/devices/{outsider}/cable-peer-names")
    assert r.status_code == 404
    assert r.json() == {"detail": DEVICE_NOT_IN_RESERVATION}
    assert fake.calls == []


@pytest.mark.asyncio
async def test_a_device_with_no_cables_names_nothing_and_asks_inventory_nothing(upstream):
    dut = str(uuid.uuid4())
    fake = upstream([], {})
    rid = await _insert_reservation([dut])
    async with _client_as(OWNER_ID) as c:
        r = await c.get(f"/{rid}/devices/{dut}/cable-peer-names")
    assert r.status_code == 200
    assert r.json()["peers"] == []
    assert fake.paths() == ["/connections"]


# --- what is named -----------------------------------------------------------


@pytest.mark.asyncio
async def test_a_far_end_inventory_does_not_return_is_left_out_and_a_blank_name_is_kept(upstream):
    dut, deleted, blank = (str(uuid.uuid4()) for _ in range(3))
    upstream([_cable(dut, deleted), _cable(dut, blank)], {blank: "   "})
    peers = await fetch_cable_peer_names(uuid.UUID(dut), "Bearer t")
    assert peers == [(uuid.UUID(blank), "   ")]


# Every kind inventory's batch entry can carry, and whether a far end of that kind is
# named: only a switch. A null kind (a template with no driver), a missing or
# unreadable kind, and an unknown string are left out, never named.
FAR_END_KINDS = [
    ("Management", False),
    ("Layer 1 Switch", True),
    ("Layer 2 Switch", True),
    ("Layer 3 Switch", True),
    ("Hypervisor", False),
    (None, False),
    (NO_KIND_KEY, False),
    (7, False),
    (["Layer 2 Switch"], False),
    ("layer 2 switch", False),
]


@pytest.mark.asyncio
async def test_only_a_far_end_that_is_a_switch_is_named(upstream):
    dut = str(uuid.uuid4())
    far = [str(uuid.uuid4()) for _ in FAR_END_KINDS]
    fake = upstream([_cable(dut, f) for f in far], {f: f"n{i}" for i, f in enumerate(far)})
    fake.kinds = {f: kind for f, (kind, _) in zip(far, FAR_END_KINDS, strict=True)}
    rid = await _insert_reservation([dut])
    async with _client_as(OWNER_ID) as c:
        r = await c.get(f"/{rid}/devices/{dut}/cable-peer-names")
    assert r.status_code == 200, r.text
    expected = sorted(
        (
            {"device_id": f, "name": f"n{i}"}
            for i, (f, (_, switch)) in enumerate(zip(far, FAR_END_KINDS, strict=True))
            if switch
        ),
        key=lambda p: p["device_id"],
    )
    assert r.json()["peers"] == expected
    assert len(expected) == 3
    # Every far end was asked about; the kind decides, not what was asked.
    assert sorted(fake.calls[-1]["json"]["device_ids"]) == sorted(far)


@pytest.mark.asyncio
async def test_a_loopback_and_a_repeated_far_end_are_asked_once(upstream):
    dut, switch = str(uuid.uuid4()), str(uuid.uuid4())
    fake = upstream(
        [_cable(dut, dut), _cable(dut, switch), _cable(switch, dut)], {switch: "sw", dut: "me"}
    )
    peers = await fetch_cable_peer_names(uuid.UUID(dut), "Bearer t")
    assert peers == [(uuid.UUID(switch), "sw")]
    assert fake.calls[-1]["json"] == {"device_ids": [switch]}


@pytest.mark.asyncio
async def test_every_page_of_cables_is_read_and_names_are_asked_in_batches(upstream):
    dut = str(uuid.uuid4())
    far = [str(uuid.uuid4()) for _ in range(CONNECTIONS_PAGE_SIZE + 3)]
    fake = upstream([_cable(dut, f) for f in far], {f: f"n-{f}" for f in far})
    peers = await fetch_cable_peer_names(uuid.UUID(dut), "Bearer t")
    assert len(peers) == len(far)
    assert [c["params"]["skip"] for c in fake.calls if c["path"] == "/connections"] == [
        0,
        CONNECTIONS_PAGE_SIZE,
    ]
    sizes = [len(c["json"]["device_ids"]) for c in fake.calls if c["json"]]
    assert sizes == [INVENTORY_BATCH_MAX_IDS, len(far) - INVENTORY_BATCH_MAX_IDS]


@pytest.mark.asyncio
async def test_an_empty_page_ends_the_walk_whatever_the_total_says(upstream):
    dut = str(uuid.uuid4())
    fake = upstream([], {})
    fake.connections_answer = httpx.Response(200, json={"items": [], "total": 9})
    assert await fetch_cable_peer_names(uuid.UUID(dut), "Bearer t") == []
    assert fake.paths() == ["/connections"]


# --- the walk over the cables (issue #2021) ----------------------------------


@pytest.mark.asyncio
async def test_a_cabling_that_repeats_its_first_page_is_503_never_a_part_of_the_names(upstream):
    """A cabling that ignores `skip` and answers page 1 again, with a `total` of two
    pages, used to end the walk with the second page's switches missing from the answer.
    Repeats are not counted, so the walk ends at the shared page bound (200) and the
    route answers its 503."""
    dut = str(uuid.uuid4())
    far = [str(uuid.uuid4()) for _ in range(CONNECTIONS_PAGE_SIZE)]
    fake = upstream([], {f: "sw" for f in far})
    fake.connections_answer = httpx.Response(
        200, json={"items": [_cable(dut, f) for f in far], "total": 2 * CONNECTIONS_PAGE_SIZE}
    )
    rid = await _insert_reservation([dut])
    async with _client_as(OWNER_ID) as c:
        r = await c.get(f"/{rid}/devices/{dut}/cable-peer-names")
    assert r.status_code == 503
    assert r.json() == {"detail": "cabling GET /connections answered a body that could not be read"}
    assert fake.paths() == ["/connections"] * 200


@pytest.mark.asyncio
async def test_a_cable_created_during_the_walk_hides_no_far_end(upstream, monkeypatch):
    """Cabling lists newest first, so a cable created after page 1 was read pushes that
    page's last cable onto page 2 again: an honest answer, not a refusal, and every
    switch cabled when the walk began is named."""
    monkeypatch.setattr(cable_peer_names, "CONNECTIONS_PAGE_SIZE", 3)
    dut = str(uuid.uuid4())
    far = [str(uuid.uuid4()) for _ in range(6)]
    fake = upstream([_cable(dut, f) for f in far], {f: f"n-{f}" for f in far})
    real = Upstream.__call__

    async def then_one_is_created(self, *args, **kwargs):
        answer = await real(self, *args, **kwargs)
        if len(self.calls) == 1:
            self.cables.insert(0, _cable(dut, str(uuid.uuid4())))
        return answer

    monkeypatch.setattr(Upstream, "__call__", then_one_is_created)
    peers = await fetch_cable_peer_names(uuid.UUID(dut), "Bearer t")
    assert {str(p) for p, _ in peers} == set(far)
    # Six distinct cables of a `total` of 7: the walk asks once more and gets an empty page.
    skips = [c["params"]["skip"] for c in fake.calls if c["path"] == "/connections"]
    assert skips == [0, 3, 6, 7]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("page_sizes", "skips"),
    [((3, 500, 497), [0, 3, 503]), ((250, 250, 250, 250), [0, 250, 500, 750])],
    ids=["a-short-first-page", "a-smaller-page-cap"],
)
async def test_a_short_page_does_not_end_the_walk_before_the_total(
    upstream, monkeypatch, page_sizes, skips
):
    """RES-VIEW-9: a cabling that answers fewer cables than asked for while `total` says
    there are more. The walk goes on from the row after the last one read and names all
    1,000 far ends, never the short page's alone."""
    dut = str(uuid.uuid4())
    far = [str(uuid.uuid4()) for _ in range(1000)]
    cables = [_cable(dut, f) for f in far]
    fake = upstream([], {f: f"n-{f}" for f in far})
    real = Upstream.__call__
    sizes = iter(page_sizes)

    async def short_pages(self, base_url, method, path, *, params=None, **kwargs):
        if path == "/connections":
            page = cables[params["skip"] : params["skip"] + next(sizes)]
            self.connections_answer = httpx.Response(200, json={"items": page, "total": 1000})
        return await real(self, base_url, method, path, params=params, **kwargs)

    monkeypatch.setattr(Upstream, "__call__", short_pages)
    peers = await fetch_cable_peer_names(uuid.UUID(dut), "Bearer t")
    assert {str(p) for p, _ in peers} == set(far)
    assert [c["params"]["skip"] for c in fake.calls if c["path"] == "/connections"] == skips


# --- failures: 503 with fixed words, never upstream text --------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("which", "answer", "detail"),
    [
        (
            "connections",
            httpx.Response(503, json={"detail": "secret upstream text"}),
            "cabling GET /connections returned 503",
        ),
        (
            "connections",
            httpx.Response(403, json={"detail": "x"}),
            "cabling GET /connections returned 403",
        ),
        (
            "connections",
            httpx.Response(200, text="<html>secret upstream text</html>"),
            "cabling GET /connections answered a body that could not be read",
        ),
        (
            "connections",
            httpx.Response(200, json={"items": "x", "total": 1}),
            "cabling GET /connections answered a body that could not be read",
        ),
        (
            "connections",
            httpx.Response(200, json={"items": [{"device_a_id": "nope"}], "total": 1}),
            "cabling GET /connections answered a body that could not be read",
        ),
        (
            "connections",
            httpx.Response(200, json={"items": [], "total": True}),
            "cabling GET /connections answered a body that could not be read",
        ),
        (
            "connections",
            httpx.Response(200, json={"items": [], "total": -1}),
            "cabling GET /connections answered a body that could not be read",
        ),
        (
            "connections",
            httpx.Response(
                200,
                json={
                    "items": [
                        {"device_a_id": str(uuid.UUID(int=1)), "device_b_id": str(uuid.UUID(int=2))}
                    ],
                    "total": 1,
                },
            ),
            "cabling GET /connections answered a body that could not be read",
        ),
        (
            "names",
            httpx.Response(500, text="secret upstream text"),
            "inventory POST /internal/devices/batch returned 500",
        ),
        (
            "names",
            httpx.Response(200, json={"items": []}),
            "inventory POST /internal/devices/batch answered a body that could not be read",
        ),
        (
            "names",
            httpx.Response(200, json=[{"id": "x", "name": "n"}]),
            "inventory POST /internal/devices/batch answered a body that could not be read",
        ),
        (
            "names",
            httpx.Response(200, json=[{"id": str(uuid.uuid4()), "name": None}]),
            "inventory POST /internal/devices/batch answered a body that could not be read",
        ),
    ],
)
async def test_an_unusable_answer_is_503_with_fixed_words(upstream, which, answer, detail):
    dut, switch = str(uuid.uuid4()), str(uuid.uuid4())
    fake = upstream([_cable(dut, switch)], {switch: "sw"})
    if which == "connections":
        fake.connections_answer = answer
    else:
        fake.names_answer = answer
    rid = await _insert_reservation([dut])
    async with _client_as(OWNER_ID) as c:
        r = await c.get(f"/{rid}/devices/{dut}/cable-peer-names")
    assert r.status_code == 503
    assert r.json() == {"detail": detail}
    assert "secret" not in r.text


@pytest.mark.asyncio
@pytest.mark.parametrize("which", ["/connections", "/internal/devices/batch"])
async def test_a_transport_failure_is_503_naming_the_service(upstream, monkeypatch, which):
    dut, switch = str(uuid.uuid4()), str(uuid.uuid4())
    fake = upstream([_cable(dut, switch)], {switch: "sw"})

    async def failing(base_url, method, path, **kw):
        if path == which:
            raise httpx.ConnectError("secret address 10.0.0.1")
        return await fake(base_url, method, path, **kw)

    monkeypatch.setattr(cable_peer_names, "call_service", failing)
    rid = await _insert_reservation([dut])
    async with _client_as(OWNER_ID) as c:
        r = await c.get(f"/{rid}/devices/{dut}/cable-peer-names")
    service = "cabling" if which == "/connections" else "inventory"
    assert r.status_code == 503
    assert r.json() == {"detail": f"Failed to contact {service} service: ConnectError"}


@pytest.mark.asyncio
async def test_no_internal_token_is_503_and_sends_nothing(upstream, monkeypatch):
    dut = str(uuid.uuid4())
    fake = upstream([], {})
    monkeypatch.setattr(settings, "internal_api_token", "")
    rid = await _insert_reservation([dut])
    async with _client_as(OWNER_ID) as c:
        r = await c.get(f"/{rid}/devices/{dut}/cable-peer-names")
    assert r.status_code == 503
    assert r.json() == {"detail": "internal_api_token not configured; cable peer names not read"}
    assert fake.calls == []


@pytest.mark.asyncio
async def test_reads_not_done_within_the_deadline_are_503(upstream, monkeypatch):
    import asyncio

    dut = str(uuid.uuid4())
    upstream([], {})
    monkeypatch.setattr(cable_peer_names, "PEER_NAMES_DEADLINE_SECONDS", 0.05)

    async def slow(*a, **kw):
        await asyncio.sleep(5)

    monkeypatch.setattr(cable_peer_names, "call_service", slow)
    rid = await _insert_reservation([dut])
    async with _client_as(OWNER_ID) as c:
        r = await c.get(f"/{rid}/devices/{dut}/cable-peer-names")
    assert r.status_code == 503
    assert r.json() == {"detail": PEER_NAMES_DEADLINE_PASSED}


@pytest.mark.asyncio
async def test_no_database_connection_is_held_during_the_reads(upstream, monkeypatch):
    """The route gives its pooled connection back before it waits on cabling and
    inventory: when the reads run, the request's session is in no transaction."""
    from app.routers import reservations as router_module

    sessions = []

    async def remembered_db():
        async with TestSessionLocal() as session:
            sessions.append(session)
            yield session

    in_transaction_during_read: list[list[bool]] = []

    async def peers_noting_the_session(device_id, authorization):
        in_transaction_during_read.append([s.in_transaction() for s in sessions])
        return []

    dut = str(uuid.uuid4())
    upstream([], {})
    monkeypatch.setattr(router_module, "fetch_cable_peer_names", peers_noting_the_session)
    rid = await _insert_reservation([dut])
    async with _client_as(OWNER_ID) as c:
        app.dependency_overrides[get_db] = remembered_db
        r = await c.get(f"/{rid}/devices/{dut}/cable-peer-names")
    assert r.status_code == 200, r.text
    assert in_transaction_during_read == [[False]]
