"""Cabling is told which devices of a live reservation its dynamic requests made, whichever
step makes the fork and also for a fork that exists (RES-FORK-1, RES-FORK-29).

Through the real routes and the real sweep, with nothing patched between this service and
the network: respx answers for inventory and cabling, and keeps one fork per reservation as
cabling does. What cabling draws of it is cabling's `test_fork_instances.py`.
"""

import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import respx
from app.config import settings
from app.database import Base, engine, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.reservation import (
    Reservation,
    ReservationDynamicRequest,
    ReservationStatus,
    TopologyType,
)
from app.routers.reservations import bearer_scheme
from app.services import fork_instances, reservation_service
from app.services.fork_device_set import DeviceSet
from app.tasks import expiration
from httpx import ASGITransport, AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests._harness import override_bearer

Session = async_sessionmaker(engine, expire_on_commit=False)
INV, CAB = settings.inventory_service_url, settings.cabling_service_url
OWNER, TOPOLOGY = uuid.uuid4(), uuid.uuid4()
TOKEN = "token-2652"
LIVE, MAKING = ReservationStatus.ACTIVE, ReservationStatus.PENDING_PROVISION


@pytest.fixture(autouse=True)
async def _clean(monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", TOKEN)
    monkeypatch.setattr(fork_instances, "_told", {})
    for name in ("_fork_backstop_attempts", "_fork_backstop_last_asked"):
        monkeypatch.setattr(expiration, name, {})
    monkeypatch.setattr(expiration, "_instance_draw_after", uuid.UUID(int=0))
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest.fixture
async def client():
    async def _get_db():
        async with Session() as session:
            yield session

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[bearer_scheme] = override_bearer
    app.dependency_overrides[get_current_user_payload] = lambda: {
        "sub": str(OWNER),
        "username": "owner",
        "role": "user",
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as made:
        yield made


class Network:
    """Inventory's devices, and cabling's forks by reservation: what each was told."""

    def __init__(self, router):
        self.devices: dict[str, dict] = {}
        self.forks: dict[str, set[str]] = {}
        self.creates: list[dict] = []
        self.reads = self.device_reads = 0
        self.cabling_says: httpx.Response | None = None
        router.get(url__regex=rf"{INV}/devices/(?P<id>[^/]+)/internal$").mock(
            side_effect=self._device
        )
        router.post(f"{CAB}/internal/forks").mock(side_effect=self._create)
        router.get(url__regex=rf"{CAB}/internal/forks\?").mock(side_effect=self._listing)
        router.get(url__regex=rf"{CAB}/internal/forks/(?P<id>[^/?]+)$").mock(side_effect=self._fork)
        router.post(url__regex=rf"{CAB}/internal/forks/[^/]+/archive$").respond(200, json={})
        router.put(url__regex=rf"{CAB}/internal/forks/[^/]+/device-set$").respond(204)
        router.post(url__regex=rf"{INV}/.*").respond(200, json={})

    def device(self, *, instance: bool, **fields) -> uuid.UUID:
        made = uuid.uuid4()
        self.devices[str(made)] = {
            "id": str(made),
            "name": f"dev {made}",
            "topology_type": "CLOUD" if instance else "PHYSICAL",
            "connection_type": "Hypervisor" if instance else "Management",
            "template_name": "small vm",
            "template_icon": None,
            "exclusive": True,
            "request_id": str(uuid.uuid4()) if instance else None,
            "field_data": {"password": "never sent"},
            **fields,
        }
        return made

    def _device(self, request, id):
        self.device_reads += 1
        found = self.devices.get(id, 404)
        if isinstance(found, int):
            return httpx.Response(found, json={"detail": "x"})
        return httpx.Response(200, json=found)

    def _create(self, request):
        body = json.loads(request.content)
        self.creates.append(body)
        if self.cabling_says is not None:
            return self.cabling_says
        told = {i["id"] for i in body.get("instances", [])}
        self.forks.setdefault(body["reservation_id"], set()).update(told)
        return httpx.Response(201, json={"fork_id": str(uuid.uuid4()), "version_number": 1})

    def _fork(self, request, id):
        self.reads += 1
        if id not in self.forks:
            return httpx.Response(404, json={"detail": "Fork not found"})
        drawn = sorted(self.forks[id])
        nodes = [{"id": d, "data": {"device": {"id": d}}} for d in drawn]
        return httpx.Response(200, json={"drawn": drawn, "canvas_data": {"nodes": nodes}})

    def _listing(self, request):
        forks = [{"reservation_id": rid, "latest_fork_version": 1} for rid in self.forks]
        ids = [fork["reservation_id"] for fork in forks]
        return httpx.Response(200, json={"reservation_ids": ids, "forks": forks, "total": len(ids)})

    def drawn(self, rid: uuid.UUID) -> list[str] | None:
        return sorted(self.forks[str(rid)]) if str(rid) in self.forks else None


@pytest.fixture
def network():
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        yield Network(router)


def _ids(devices) -> list[str]:
    return sorted(map(str, devices))


async def _book(*, devices=(), requests=0, status=LIVE, topology=None, rid=None) -> uuid.UUID:
    now = datetime.now(timezone.utc)
    row = Reservation(
        id=rid or uuid.uuid4(),
        user_id=OWNER,
        topology_id=topology,
        topology_type=TopologyType.PHYSICAL,
        start_time=now - timedelta(hours=1),
        end_time=now + timedelta(hours=4),
        provision_started_at=now,
        status=status,
    )
    row.add_devices(devices, {})
    row.dynamic_requests = [
        ReservationDynamicRequest(template_id=uuid.uuid4()) for _ in range(requests)
    ]
    async with Session() as db:
        db.add(row)
        await db.commit()
    return row.id


async def _made(client, rid, devices, succeeded=True):
    return await client.post(
        f"/internal/{rid}/provision-result",
        json={"succeeded": succeeded, "device_ids": _ids(devices)},
        headers={"X-Internal-Token": TOKEN},
    )


async def _sweep():
    await expiration._run_fork_archive_reconcile()


def _restart():
    fork_instances._told.clear()


# --- the three bookings, and the three steps that make a fork ---

BOOKINGS = {
    "no topology": (None, 0),
    "a topology of placeholders": (TOPOLOGY, 0),
    "physical devices too": (TOPOLOGY, 2),
    "physical devices, no topology": (None, 2),
}


@pytest.mark.parametrize("booking", BOOKINGS)
@pytest.mark.parametrize("step", ["the provision result", "the sweep", "the first read"])
async def test_whichever_step_makes_the_fork_names_every_instance_once(
    client, network, booking, step
):
    topology, count = BOOKINGS[booking]
    physical = [network.device(instance=False) for _ in range(count)]
    vms = [network.device(instance=True) for _ in range(3)]
    rid = await _book(devices=physical, requests=3, status=MAKING, topology=topology)

    if step != "the provision result":
        network.cabling_says = httpx.Response(500, json={})
    answer = await _made(client, rid, vms)
    assert answer.json()["applied"] is True
    network.cabling_says = None
    if step == "the sweep":
        await _sweep()
    if step == "the first read":
        assert (await client.get(f"/{rid}/fork")).status_code == 200

    assert network.drawn(rid) == _ids(vms)
    last = network.creates[-1]
    assert _ids(i["id"] for i in last["instances"]) == _ids(vms)
    assert sorted(last["member_device_ids"]) == _ids([*physical, *vms])
    assert last["instances"][0].keys() == {
        "id",
        "name",
        "topology_type",
        "connection_type",
        "template_name",
    }

    # A repeated callback, a read, and a sweep send nothing again.
    sent = len(network.creates)
    await _made(client, rid, vms)
    assert (await client.get(f"/{rid}/fork")).json()["drawn"] == _ids(vms)
    await _sweep()
    assert len(network.creates) == sent


@pytest.mark.parametrize("topology", [None, TOPOLOGY])
async def test_a_reservation_with_no_dynamic_request_is_asked_about_as_ever(
    client, network, topology
):
    """No instance is named, inventory is not read for one, and with no topology no step
    but the first read makes a fork."""
    rid = await _book(devices=[network.device(instance=False)], topology=topology)
    await _sweep()
    assert network.drawn(rid) == (None if topology is None else [])
    await client.get(f"/{rid}/fork")
    (body,) = network.creates
    assert body.keys() == {
        "reservation_id",
        "parent_topology_id",
        "parent_version_id",
        "created_by",
        "device_set_number",
        "member_device_ids",
    }
    await _sweep()
    assert (len(network.creates), network.reads) == (1, 2 if topology is None else 1)
    assert network.device_reads == 0


async def test_a_booking_that_starts_with_neither_makes_no_fork(client, network):
    rid = await _book(devices=[network.device(instance=False)])
    async with Session() as db:
        started = await reservation_service.get_reservation(db, rid, OWNER)
        await reservation_service._make_fork_of_started_booking(db, started)
    assert network.creates == []


# --- a fork that was made before ---


@pytest.mark.parametrize("answer", [409, 500])
async def test_instances_cabling_refused_are_owed_to_the_next_sweep(client, network, answer):
    vm = network.device(instance=True)
    rid = await _book(devices=[vm], requests=1)
    network.forks[str(rid)] = set()
    network.cabling_says = httpx.Response(answer, json={"detail": "no"})
    await _sweep()
    network.cabling_says = None
    await _sweep()
    assert network.drawn(rid) == [str(vm)]


@pytest.mark.parametrize("step", ["a read", "the sweep"])
@pytest.mark.parametrize("topology", [None, TOPOLOGY])
async def test_a_fork_from_before_is_completed_once(client, network, topology, step):
    vms = [network.device(instance=True) for _ in range(2)]
    rid = await _book(devices=vms, requests=2, topology=topology)
    network.forks[str(rid)] = set()
    for _ in range(3):
        if step == "a read":
            assert (await client.get(f"/{rid}/fork")).json()["drawn"] == _ids(vms)
        else:
            await _sweep()
    assert (network.drawn(rid), len(network.creates)) == (_ids(vms), 1)
    _restart()
    await _sweep()
    await _sweep()
    assert len(network.creates) == 2


async def test_the_sweep_reaches_every_fork_from_before(client, network):
    rids = []
    for _ in range(12):
        rid = await _book(devices=[network.device(instance=True)], requests=1)
        network.forks[str(rid)] = set()
        rids.append(rid)
    for tick in (5, 10, 12):
        await _sweep()
        assert sum(1 for rid in rids if network.drawn(rid)) == tick


async def test_a_fork_that_keeps_failing_holds_no_other_back(client, network):
    rids = []
    for number in range(1, 8):
        rid = uuid.UUID(int=number)
        rids.append(await _book(devices=[network.device(instance=True)], requests=1, rid=rid))
        network.forks[str(rid)] = set()
    fine = rids[-1]
    for device in list(network.devices.values())[:-1]:
        network.devices[device["id"]] = 503
    for _ in range(2):
        await _sweep()
    assert network.drawn(fine) != []


async def test_a_fork_cabling_refused_for_good_is_not_asked_for_again(client, network):
    """Drawing waits for the fork: it is no second way to ask for one that was refused."""
    rid = await _book(devices=[network.device(instance=True)], requests=1, topology=TOPOLOGY)
    network.cabling_says = httpx.Response(409, json={"detail": {"error": "fork_device_not_member"}})
    for _ in range(3):
        await _sweep()
    assert len(network.creates) == 1
    reservation_service.clear_fork_membership_refused(rid)


@pytest.mark.parametrize("status", [s for s in ReservationStatus if s != LIVE])
async def test_a_set_read_as_not_live_names_no_instance(status):
    async def never(device_ids):
        raise AssertionError("inventory was asked")

    devices = DeviceSet(1, (uuid.uuid4(),), status, None, books_instances=True)
    assert await fork_instances.held_instances(devices, never, LookupError) == (
        fork_instances.HeldInstances()
    )


async def test_a_read_is_answered_when_the_drawing_fails(client, network):
    rid = await _book(devices=[network.device(instance=True)], requests=1)
    network.forks[str(rid)] = set()
    network.cabling_says = httpx.Response(500, json={})
    answer = await client.get(f"/{rid}/fork")
    assert (answer.status_code, answer.json()["drawn"]) == (200, [])
    await _sweep()
    network.cabling_says = None
    assert (await client.get(f"/{rid}/fork")).json()["drawn"] != []


async def test_a_canvas_that_lacks_what_was_told_is_told_again(client, network):
    """Cabling was from before it drew them when it was told, and is not any more."""
    vms = [network.device(instance=True) for _ in range(2)]
    rid = await _book(devices=vms, requests=2)
    await _sweep()
    network.forks[str(rid)] = {str(vms[0])}
    await _sweep()
    assert len(network.creates) == 1
    for _ in range(3):
        assert (await client.get(f"/{rid}/fork")).json()["drawn"] == _ids(vms)
    assert len(network.creates) == 2


async def test_an_edit_of_the_devices_is_told_once_more(client, network):
    vms = [network.device(instance=True) for _ in range(2)]
    rid = await _book(devices=vms, requests=2)
    network.forks[str(rid)] = set()
    await _sweep()
    async with Session() as db:
        row = await db.get(Reservation, rid)
        row.replace_devices([vms[1]], {}, name_kept=False)
        await db.commit()
    await _sweep()
    assert [_ids(i["id"] for i in c["instances"]) for c in network.creates] == [
        _ids(vms),
        _ids(vms[1:]),
    ]


# --- what is not live, and what cannot be read ---

ENDED = [s for s in ReservationStatus if s != LIVE]


@pytest.mark.parametrize("status", ENDED)
async def test_a_reservation_that_is_not_live_gets_nothing(client, network, status):
    vms = [network.device(instance=True)]
    rid = await _book(devices=vms, requests=1, status=status, topology=TOPOLOGY)
    await _sweep()
    assert (await client.get(f"/{rid}/fork")).status_code == 404
    assert network.creates == []
    network.forks[str(rid)] = set()
    assert (await client.get(f"/{rid}/fork")).json()["drawn"] == []
    await _sweep()
    assert network.creates == []


@pytest.mark.parametrize("topology", [None, TOPOLOGY])
async def test_one_instance_that_fails_fails_the_reservation_and_nothing_is_drawn(
    client, network, topology
):
    rid = await _book(requests=2, status=MAKING, topology=topology)
    answer = await _made(client, rid, [], succeeded=False)
    assert answer.json()["applied"] is True
    async with Session() as db:
        row = await db.get(Reservation, rid)
        assert (row.status, list(row.device_ids)) == (ReservationStatus.FAILED, [])
    await _sweep()
    assert network.creates == []


@pytest.mark.parametrize("ended", ["cancelled", "timed out"])
@pytest.mark.parametrize("topology", [None, TOPOLOGY])
async def test_a_callback_after_the_end_makes_no_fork(client, network, topology, ended):
    vms = [network.device(instance=True)]
    rid = await _book(requests=1, status=MAKING, topology=topology)
    if ended == "cancelled":
        assert (await client.delete(f"/{rid}")).status_code == 204
    else:
        async with Session() as db:
            await db.execute(
                update(Reservation)
                .where(Reservation.id == rid)
                .values(provision_started_at=datetime.now(timezone.utc) - timedelta(days=1))
            )
            await db.commit()
        await expiration._run_expiration_cycle()
    answer = await _made(client, rid, vms)
    assert answer.json()["applied"] is False
    await _sweep()
    assert (await client.get(f"/{rid}/fork")).status_code == 404
    assert network.creates == []


@pytest.mark.parametrize(("other", "asked_again"), [(503, True), (404, False), ("physical", False)])
async def test_an_unread_device_is_asked_for_again_and_one_that_is_gone_is_not(
    client, network, other, asked_again
):
    """A device that was not read may be an instance. One inventory does not have is none."""
    vm, odd = network.device(instance=True), network.device(instance=False)
    if other != "physical":
        network.devices[str(odd)] = other
    rid = await _book(devices=[vm, odd], requests=1)
    network.forks[str(rid)] = set()
    await _sweep()
    assert network.drawn(rid) == [str(vm)]
    await _sweep()
    assert len(network.creates) == (2 if asked_again else 1)


async def test_a_fork_does_not_wait_for_an_inventory_that_hangs(client, network, monkeypatch):
    async def hangs(device_ids):
        await asyncio.sleep(60)

    vm = network.device(instance=True)
    rid = await _book(devices=[vm], requests=1, topology=TOPOLOGY)
    with monkeypatch.context() as hanging:
        hanging.setattr(fork_instances, "READ_SECONDS", 0.05)
        hanging.setattr("app.services.reservation_service._fetch_devices_best_effort", hangs)
        await _sweep()
    assert network.drawn(rid) == []
    # They are owed until inventory answers.
    await _sweep()
    assert network.drawn(rid) == [str(vm)]


async def test_what_is_kept_goes_with_the_reservation(client, network):
    rid = await _book(devices=[network.device(instance=True)], requests=1)
    await client.get(f"/{rid}/fork")
    assert rid in fork_instances._told
    async with Session() as db:
        await db.execute(
            update(Reservation)
            .where(Reservation.id == rid)
            .values(status=ReservationStatus.COMPLETED)
        )
        await db.commit()
    await _sweep()
    assert fork_instances._told == {}
