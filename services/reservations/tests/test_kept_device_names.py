"""The device names a reservation keeps (issue #2150).

- RES-CREATE-24: every writer of a reservation's device set (create, the device edit, the
  attach of instance devices) stores each device's name with its membership; a device
  that stays keeps the name it joined with. A scan of `app/` holds the writers to the two
  model methods that take the names.
- RES-SWEEP-12: the sweep names the nameless instance devices of live reservations, and
  a cancel of the sweep passes through it.
- RES-VIEW-10: `device_names` is answered once the reservation has ended, to its owner and
  admins only.
- RES-VIEW-11: `device_added_at`, the time each of those memberships was written, is
  answered while the reservation is ACTIVE, to its owner and admins only.
- OPS-REPORT-25: the report names a device row by inventory's current name, else by the
  kept one.

Uses app.database's engine: the sweep's own sessions are bound to it.
"""

import ast
import asyncio
import csv
import io
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import respx
from app.config import settings
from app.database import Base, engine, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.activity_ledger import ActivityLedgerStart
from app.models.reservation import (
    DEVICE_NAME_MAX_LENGTH,
    Reservation,
    ReservationDevice,
    ReservationDynamicRequest,
    ReservationStatus,
    usable_device_name,
)
from app.routers.reservations import bearer_scheme
from app.services import reservation_service as svc
from app.tasks import expiration
from fastapi.security import HTTPAuthorizationCredentials
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests._loop_steps import EXPIRATION_STEPS

SessionLocal = async_sessionmaker(engine, expire_on_commit=False)
SVC = "app.services.reservation_service"
TOKEN = "internal-test-token"
OWNER, OTHER, ADMIN = (uuid.uuid4() for _ in range(3))
FW, SW, NEW, VM = (uuid.uuid4() for _ in range(4))
TEMPLATE = uuid.uuid4()
S = ReservationStatus
# Spelled out, not the app's `ENDED_STATUSES`: a test that takes its expectation from the
# constant it holds passes whatever the constant says.
ENDED = (S.COMPLETED, S.CANCELLED, S.FAILED)


@pytest.fixture(autouse=True)
async def database():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    app.dependency_overrides.clear()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


def as_user(user_id: uuid.UUID, role: str = "user") -> AsyncClient:
    async def db():
        async with SessionLocal() as session:
            yield session

    app.dependency_overrides[get_db] = db
    app.dependency_overrides[get_current_user_payload] = lambda: {
        "sub": str(user_id),
        "username": "someone",
        "role": role,
    }
    app.dependency_overrides[bearer_scheme] = lambda: HTTPAuthorizationCredentials(
        scheme="Bearer", credentials="token"
    )
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def record(device_id: uuid.UUID, name: object, request_id: object = None, **fields) -> dict:
    return {
        "id": str(device_id),
        "name": name,
        "topology_type": "PHYSICAL",
        "status": "AVAILABLE",
        "exclusive": True,
        "template_id": str(uuid.uuid4()),
        "request_id": None if request_id is None else str(request_id),
        **fields,
    }


def inventory(*records: dict, judge: bool = False):
    """Inventory as the two writers that act for a user read it, and nothing else out.
    The judge of an admin's add (RES-PATCH-7) is passed unless `judge`."""

    async def fetch(device_ids, token):
        by_id = {r["id"]: r for r in records}
        return [by_id[str(d)] for d in device_ids]

    patches = [
        patch(f"{SVC}._fetch_devices", new=fetch),
        patch(f"{SVC}._update_device_statuses", new=AsyncMock()),
        patch(f"{SVC}._release_exclusive_devices_best_effort", new=AsyncMock()),
        patch("app.routers.reservations._fetch_visible_device_ids", AsyncMock(return_value=None)),
    ]
    if not judge:
        patches.append(patch(f"{SVC}._judge_added_devices_for_owner", new=AsyncMock()))
    return patches


class _All:
    def __init__(self, patches):
        self.patches = patches

    def __enter__(self):
        for p in self.patches:
            p.start()

    def __exit__(self, *exc):
        for p in self.patches:
            p.stop()


async def insert(
    names: dict[uuid.UUID, str | None],
    status: ReservationStatus = S.ACTIVE,
    *,
    owner: uuid.UUID = OWNER,
    instances: int = 0,
    joined: datetime | None = None,
) -> uuid.UUID:
    now = datetime.now(timezone.utc)
    row = Reservation(
        id=uuid.uuid4(),
        user_id=owner,
        owner_name="booker",
        topology_type="PHYSICAL",
        start_time=now - timedelta(hours=1),
        end_time=now + timedelta(hours=1),
        status=status,
    )
    row.devices = [
        ReservationDevice(device_id=d, device_name=n, **({"added_at": joined} if joined else {}))
        for d, n in names.items()
    ]
    row.dynamic_requests = [
        ReservationDynamicRequest(template_id=TEMPLATE) for _ in range(instances)
    ]
    async with SessionLocal() as db:
        db.add(row)
        await db.commit()
    return row.id


async def stored(reservation_id) -> dict[uuid.UUID, str | None]:
    async with SessionLocal() as db:
        rows = await db.execute(
            select(ReservationDevice.device_id, ReservationDevice.device_name).where(
                ReservationDevice.reservation_id == uuid.UUID(str(reservation_id))
            )
        )
        return {row[0]: row[1] for row in rows}


# --- What counts as a name --------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "kept"),
    [
        ("fw-01", "fw-01"),
        (" fw 01 ", " fw 01 "),
        ("n" * DEVICE_NAME_MAX_LENGTH, "n" * DEVICE_NAME_MAX_LENGTH),
        ("n" * (DEVICE_NAME_MAX_LENGTH + 1), None),
        ("fw\x0001", None),
        ("", None),
        (" \t", None),
        (None, None),
        (7, None),
    ],
)
def test_only_a_name_the_column_takes_is_kept_and_as_given(value, kept):
    assert usable_device_name(value) == kept


# --- The writers (RES-CREATE-24) --------------------------------------------------


@pytest.mark.parametrize("ahead", [timedelta(0), timedelta(days=1)], ids=["now", "scheduled"])
async def test_create_stores_each_devices_name(ahead):
    start = datetime.now(timezone.utc) + ahead
    with _All(inventory(record(FW, "fw-01"), record(SW, "  "))):
        async with as_user(OWNER) as client:
            resp = await client.post(
                "/",
                json={
                    "device_ids": [str(FW), str(SW)],
                    "start_time": start.isoformat(),
                    "end_time": (start + timedelta(hours=1)).isoformat(),
                },
            )
    assert resp.status_code == 201, resp.text
    assert await stored(resp.json()["id"]) == {FW: "fw-01", SW: None}


async def _edit(reservation_id, caller, role, *records):
    with _All(inventory(*records)):
        async with as_user(caller, role) as client:
            resp = await client.patch(
                f"/{reservation_id}", json={"device_ids": [r["id"] for r in records]}
            )
    assert resp.status_code == 200, resp.text


async def test_an_edit_names_the_added_device_and_keeps_the_name_a_device_joined_with():
    """The kept device was renamed since; the removed one takes its name with it."""
    rid = await insert({FW: "fw-01", SW: "sw-01"})
    await _edit(rid, OWNER, "user", record(FW, "renamed"), record(NEW, "new-01"))
    assert await stored(rid) == {FW: "fw-01", NEW: "new-01"}


@pytest.mark.parametrize(
    ("caller", "role", "named"),
    [(OWNER, "user", "fw-01"), (ADMIN, "admin", None)],
    ids=["owner", "admin"],
)
async def test_only_the_owners_own_edit_names_a_kept_device_that_has_no_name(caller, role, named):
    """An admin's read says nothing about what the owner may still see."""
    rid = await insert({FW: None})
    await _edit(rid, caller, role, record(FW, "fw-01"), record(NEW, "new-01"))
    assert await stored(rid) == {FW: named, NEW: "new-01"}


@pytest.mark.parametrize(
    ("owner_is_admin", "visible", "status"),
    [
        (False, httpx.Response(200, json={"device_ids": []}), 403),
        (False, httpx.Response(503), 503),
        (False, httpx.Response(200, json={"device_ids": [str(NEW)]}), 200),
        (True, httpx.Response(503), 200),
    ],
    ids=["hidden", "unreadable", "visible", "owner-is-an-admin"],
)
async def test_an_admins_edit_stores_no_name_the_owner_could_not_read(
    monkeypatch, owner_is_admin, visible, status
):
    """Through the real judge (RES-PATCH-7), with auth's and inventory's answers faked
    under it: a refused add stores nothing, an accepted one is named, and the nameless
    device already on the reservation stays nameless either way."""
    monkeypatch.setattr(settings, "internal_api_token", TOKEN)
    rid = await insert({FW: None})
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{settings.auth_service_url}/internal/admins").respond(
            json=[str(OWNER)] if owner_is_admin else []
        )
        router.get(f"{settings.inventory_service_url}/device-groups/visible-devices").mock(
            return_value=visible
        )
        with _All(inventory(record(FW, "fw-01"), record(NEW, "new-01"), judge=True)):
            async with as_user(ADMIN, "admin") as client:
                resp = await client.patch(f"/{rid}", json={"device_ids": [str(FW), str(NEW)]})
    assert resp.status_code == status, resp.text
    added = {NEW: "new-01"} if status == 200 else {}
    assert await stored(rid) == {FW: None, **added}


async def test_the_attach_names_instance_devices_only(monkeypatch):
    """The system's read names a device only when it carries a request id: no other kind
    is shown to the owner through the reservation. A device that could not be read
    joins with no name, never with its id."""
    rid = await insert({FW: "fw-01"}, S.PENDING_PROVISION, instances=1)
    unread = uuid.uuid4()
    answers = {
        VM: record(VM, "vm-01", request_id=uuid.uuid4()),
        SW: record(SW, "not-an-instance"),
        FW: record(FW, "renamed"),
    }

    async def read(device_ids):
        return [answers.get(d, RuntimeError("no answer")) for d in device_ids]

    monkeypatch.setattr("app.routers.reservations.settings.internal_api_token", TOKEN)
    with (
        patch(f"{SVC}._fetch_devices_best_effort", new=read),
        patch(f"{SVC}._create_reservation_fork_best_effort", new=AsyncMock()),
    ):
        async with as_user(OWNER) as client:
            resp = await client.post(
                f"/internal/{rid}/provision-result",
                headers={"X-Internal-Token": TOKEN},
                json={"succeeded": True, "device_ids": [str(d) for d in (VM, SW, unread, FW, VM)]},
            )
    assert resp.json()["status"] == "ACTIVE", resp.text
    assert await stored(rid) == {FW: "fw-01", VM: "vm-01", SW: None, unread: None}


def _set_writes(source: str) -> list[str]:
    """Each write in `source` that could give a reservation a device, or a membership a
    name, past the two model methods:

    - `ReservationDevice(...)` built, and `Reservation(...)` given `device_ids=` or
      `devices=`;
    - an attribute `device_ids`, `devices`, or `device_name` assigned (alone, in a tuple,
      augmented, by index or slice, by `setattr` with the name written out) or deleted;
    - a mutating call on an attribute `device_ids` or `devices`;
    - a call whose name contains `insert` with `ReservationDevice` in its arguments or in
      what it is called on, and a `.values(...)` that names `device_name`, as a keyword or
      as a key of a dict written out.

    A class or function counts by its last name, so `models.ReservationDevice` is seen.
    It knows no types: any other object's attribute of one of those three names is taken
    for a reservation's, except one assigned directly on `self`, as the error classes
    with a `device_ids` of their own do.

    Limits, not seen: a class, function, or set under another name (`import ... as RD`,
    `ids = r.device_ids; ids.append(x)`), `Reservation(**fields)`, `setattr` or `values`
    with a name made at run time, raw SQL, and a write through one of the two methods that
    gives them wrong names or none (`add_devices(ids, {})`)."""
    found = []
    mutators = {"append", "extend", "insert", "remove", "clear", "pop"}

    def last_name(node):
        return getattr(node, "id", None) or getattr(node, "attr", None)

    def is_set(node):
        return isinstance(node, ast.Attribute) and node.attr in ("device_ids", "devices")

    def is_kept(node):
        return is_set(node) or (isinstance(node, ast.Attribute) and node.attr == "device_name")

    for node in ast.walk(ast.parse(source)):
        written = isinstance(getattr(node, "ctx", None), (ast.Store, ast.Del))
        if written and is_kept(node) and last_name(node.value) != "self":
            found.append(f"{node.attr} =")
        if written and isinstance(node, ast.Subscript) and is_set(node.value):
            found.append(f"{node.value.attr}[] =")
        if not isinstance(node, ast.Call):
            continue
        called = last_name(node.func) or ""
        keywords = {k.arg for k in node.keywords}
        if called == "ReservationDevice":
            found.append("ReservationDevice(...)")
        if called == "Reservation" and keywords & {"device_ids", "devices"}:
            found.append("Reservation(devices)")
        if called in mutators and is_set(getattr(node.func, "value", None)):
            found.append(f"{node.func.value.attr}.{called}")
        if "insert" in called and any(
            last_name(n) == "ReservationDevice" for n in ast.walk(node) if n is not node
        ):
            found.append("insert(ReservationDevice)")
        literals = {n.value for a in node.args for n in ast.walk(a) if isinstance(n, ast.Constant)}
        if called == "values" and "device_name" in keywords | literals:
            found.append("values(device_name)")
        if called == "setattr" and literals & {"device_ids", "devices", "device_name"}:
            found.append("setattr")
    return found


@pytest.mark.parametrize(
    "source",
    [
        "Reservation(user_id=u, device_ids=ids)",
        "models.Reservation(user_id=u, device_ids=ids)",
        "Reservation(user_id=u, devices=rows)",
        "r.device_ids = ids",
        "r.device_ids, x = ids, 1",
        "r.devices += rows",
        "r.devices[:] = rows",
        "del r.devices[0]",
        "setattr(r, 'devices', rows)",
        "r.device_ids.append(d)",
        "row.devices.clear()",
        "db.add(ReservationDevice(reservation_id=r, device_id=d))",
        "db.add(models.ReservationDevice(reservation_id=r, device_id=d))",
        "insert(ReservationDevice).values(reservation_id=r, device_id=d)",
        "pg_insert(models.ReservationDevice)",
        "ReservationDevice.__table__.insert()",
        "db.bulk_insert_mappings(ReservationDevice, rows)",
        "member.device_name = n",
        "update(ReservationDevice).values(device_name=n)",
        "update(ReservationDevice).values({'device_name': n})",
    ],
)
def test_the_scan_sees_a_write_past_the_two_methods(source):
    assert len(_set_writes(source)) == 1


@pytest.mark.parametrize(
    "source",
    [
        "r.add_devices(ids, names)",
        "r.replace_devices(ids, names, name_kept=True)",
        "self.device_ids = device_ids",
        "select(ReservationDevice.device_name).where(ReservationDevice.device_id.in_(ids))",
        "names = {m.device_id: m.device_name for m in r.devices}",
        "DeviceBucket(device_id=d, device_name=n)",
        "insert(OutboxEvent).values(subject=s)",
    ],
)
def test_the_scan_passes_a_read_and_a_write_through_the_methods(source):
    assert _set_writes(source) == []


def test_no_writer_goes_past_the_methods_that_take_the_names():
    root = Path(__file__).resolve().parent.parent / "app"
    found = {
        path.relative_to(root).as_posix(): sorted(writes)
        for path in sorted(root.rglob("*.py"))
        if (writes := _set_writes(path.read_text()))
    }
    assert found == {
        # The two model methods themselves, and the `device_ids` proxy the tests write by.
        "models/reservation.py": [
            "ReservationDevice(...)",
            "ReservationDevice(...)",
            "device_name =",
            "devices.append",
            "devices.remove",
        ],
        # The sweep's fill of a missing name (RES-SWEEP-12).
        "services/reservation_service.py": ["values(device_name)"],
    }


# --- The sweep (RES-SWEEP-12) -----------------------------------------------------


@pytest.fixture
def system_reads():
    """Inventory's internal per-device read: `names` holds the instance devices, `asked`
    every device asked for."""

    class Reads:
        names: dict[uuid.UUID, str] = {}
        asked: list[uuid.UUID] = []

    Reads.names, Reads.asked = {}, []

    async def read(device_ids):
        Reads.asked += device_ids
        return [
            record(d, Reads.names[d], request_id=uuid.uuid4())
            if d in Reads.names
            else record(d, "not-an-instance")
            for d in device_ids
        ]

    with patch(f"{SVC}._fetch_devices_best_effort", new=read):
        yield Reads


@pytest.mark.parametrize("status", list(S))
async def test_the_sweep_names_a_nameless_instance_device_of_a_live_reservation(
    status, system_reads
):
    system_reads.names = {VM: "vm-01"}
    rid = await insert({VM: None, FW: None}, status, instances=1)
    async with SessionLocal() as db:
        before = (await db.get(Reservation, rid)).updated_at

    assert await svc.name_live_instance_devices(None) is None

    live = status in (S.PENDING_PROVISION, S.ACTIVE)
    assert await stored(rid) == {VM: "vm-01" if live else None, FW: None}
    assert set(system_reads.asked) == ({VM, FW} if live else set())
    async with SessionLocal() as db:
        assert (await db.get(Reservation, rid)).updated_at == before


async def test_the_sweep_asks_nothing_when_no_instance_booking_lacks_a_name(system_reads):
    await insert({VM: "vm-01"}, instances=1)
    await insert({FW: None})
    assert await svc.name_live_instance_devices(None) is None
    assert system_reads.asked == []


async def test_devices_that_cannot_be_named_never_hold_the_batch(system_reads, monkeypatch):
    """Two per batch, five nameless memberships of which one, wherever it sorts, is an
    instance device: one pass of the batches names it and asks each device once."""
    monkeypatch.setattr(svc, "DEVICE_NAME_FILL_BATCH", 2)
    devices = [uuid.uuid4() for _ in range(5)]
    rids = [await insert({d: None}, instances=1) for d in devices]
    system_reads.names = {devices[3]: "vm-01"}

    after, calls = None, 0
    while True:
        after = await svc.name_live_instance_devices(after)
        calls += 1
        if after is None:
            break
    assert calls == 3
    assert sorted(system_reads.asked) == sorted(devices)
    assert await stored(rids[3]) == {devices[3]: "vm-01"}


async def test_the_sweep_never_writes_over_a_name_stored_meanwhile(monkeypatch):
    rid = await insert({VM: None}, instances=1)

    async def read(device_ids):
        async with SessionLocal() as db:
            await db.execute(update(ReservationDevice).values(device_name="first"))
            await db.commit()
        return [record(d, "second", request_id=uuid.uuid4()) for d in device_ids]

    monkeypatch.setattr(svc, "_fetch_devices_best_effort", read)
    await svc.name_live_instance_devices(None)
    assert await stored(rid) == {VM: "first"}


@pytest.mark.timeout(60)
async def test_a_cancel_during_the_sweeps_read_ends_the_loop_and_stores_no_name(monkeypatch):
    """The real loop, its real fill, and the real inventory read, with the HTTP answers
    faked: one of two instance devices has answered and the other never will when the
    loop is cancelled, as a shutdown does. The fill neither catches the cancel nor holds
    it up (no database session is open during the read), and stores neither name."""
    monkeypatch.setattr(settings, "internal_api_token", TOKEN)
    rid = await insert({VM: None, NEW: None}, instances=1)
    waiting, answered = asyncio.Event(), asyncio.Event()

    async def answer(request):
        if str(VM) in str(request.url):
            answered.set()
            return httpx.Response(200, json=record(VM, "vm-01", request_id=uuid.uuid4()))
        waiting.set()
        await asyncio.Event().wait()

    others = [name for name in EXPIRATION_STEPS if name != "name_live_instance_devices"]
    with (
        patch.multiple(expiration, **{name: AsyncMock() for name in others}),
        respx.mock() as router,
    ):
        router.get(url__startswith=f"{settings.inventory_service_url}/devices/").mock(
            side_effect=answer
        )
        loop = asyncio.create_task(expiration.expiration_loop(interval_seconds=3600))
        try:
            await waiting.wait()
            await answered.wait()
            loop.cancel()
            for _ in range(200):  # the lifecycle suite's bound for every loop
                await asyncio.sleep(0)
            assert loop.cancelled()
        finally:
            loop.cancel()
            await asyncio.wait([loop])
    assert await stored(rid) == {VM: None, NEW: None}


# --- The readers (RES-VIEW-10) ----------------------------------------------------


async def _calendar(client, visible: list[uuid.UUID]) -> dict[str, dict]:
    now = datetime.now(timezone.utc)
    with patch(
        "app.routers.reservations._fetch_visible_device_ids_strict",
        new=AsyncMock(return_value={str(d) for d in visible}),
    ):
        resp = await client.get(
            "/calendar",
            params={
                "range_start": (now - timedelta(days=1)).isoformat(),
                "range_end": (now + timedelta(days=1)).isoformat(),
            },
        )
    assert resp.status_code == 200, resp.text
    return {r["id"]: r for r in resp.json()}


@pytest.mark.parametrize("status", list(S))
async def test_the_names_are_answered_only_once_the_reservation_has_ended(status):
    rid = str(await insert({FW: "fw-01", SW: None}, status))
    async with as_user(OWNER) as client:
        read = (await client.get(f"/{rid}")).json()
        listed = (await client.get("/")).json()["items"][0]
        shown = (await _calendar(client, [FW, SW]))[rid]
    want = {str(FW): "fw-01"} if status in ENDED else {}
    assert [r["device_names"] for r in (read, listed, shown)] == [want] * 3


@pytest.mark.parametrize("status", ENDED)
async def test_another_regular_user_is_answered_no_kept_name(status):
    """Not on the calendar, the one route that shows them the row, even for a device they
    may see now; and a row whose device is gone, so not visible, they do not get at all."""
    seen = str(await insert({FW: "fw-01"}, status))
    gone = str(await insert({VM: "vm-01"}, status))
    async with as_user(OTHER) as client:
        rows = await _calendar(client, [FW])
        assert (await client.get(f"/{seen}")).status_code == 404
    assert set(rows) == {seen}
    assert rows[seen]["device_names"] == {}

    async with as_user(ADMIN, "admin") as client:
        rows = await _calendar(client, [])
        listed = (await client.get("/", params={"all": "true"})).json()["items"]
    want = {seen: {str(FW): "fw-01"}, gone: {str(VM): "vm-01"}}
    assert {i: r["device_names"] for i, r in rows.items()} == want
    assert {r["id"]: r["device_names"] for r in listed} == want


# --- When each device joined (RES-VIEW-11, issue #2320) ---------------------------

JOINED = datetime(2026, 6, 1, 8, 30, tzinfo=timezone.utc)


def _times(answer: dict) -> dict[str, datetime]:
    return {d: datetime.fromisoformat(at) for d, at in answer["device_added_at"].items()}


@pytest.mark.parametrize("status", list(S))
async def test_the_join_times_are_answered_only_while_the_reservation_is_active(status):
    rid = str(await insert({FW: "fw-01", SW: None}, status, joined=JOINED))
    async with as_user(OWNER) as client:
        read = (await client.get(f"/{rid}")).json()
        listed = (await client.get("/")).json()["items"][0]
        shown = (await _calendar(client, [FW, SW]))[rid]
    want = {str(FW): JOINED, str(SW): JOINED} if status == S.ACTIVE else {}
    assert [_times(r) for r in (read, listed, shown)] == [want] * 3


async def test_another_regular_user_is_answered_no_join_time():
    rid = str(await insert({FW: "fw-01"}, joined=JOINED))
    async with as_user(OTHER) as client:
        assert (await _calendar(client, [FW]))[rid]["device_added_at"] == {}
    async with as_user(ADMIN, "admin") as client:
        shown = (await _calendar(client, []))[rid]
        listed = (await client.get("/", params={"all": "true"})).json()["items"][0]
    assert [_times(r) for r in (shown, listed)] == [{str(FW): JOINED}] * 2


async def test_a_device_removed_and_added_again_joined_again():
    """Its membership is a new row; the device kept meanwhile joined when it did."""
    rid = await insert({FW: "fw-01", SW: "sw-01"}, joined=JOINED)
    before = datetime.now(timezone.utc) - timedelta(seconds=2)  # SQLite keeps whole seconds.
    await _edit(rid, OWNER, "user", record(FW, "fw-01"))
    # The removal's prune never reached cabling, so the add asks it for a permit.
    no_fork = AsyncMock(return_value=httpx.Response(404, json={"detail": "Fork not found"}))
    with (
        _All(inventory(record(FW, "fw-01"), record(SW, "sw-01"))),
        patch("app.services.reservation_service._cabling_fork_call", new=no_fork),
    ):
        async with as_user(OWNER) as client:
            answer = await client.patch(f"/{rid}", json={"device_ids": [str(FW), str(SW)]})
    assert answer.status_code == 200, answer.text
    times = _times(answer.json())
    assert times[str(FW)] == JOINED
    assert times[str(SW)] > before


# --- The report (OPS-REPORT-14, 15, 25) -------------------------------------------


@pytest.fixture
def upstreams():
    """Inventory's device list. Auth and execution answer 503, which the report does
    without; the transit devices are the directory's stub (conftest)."""
    with respx.mock(assert_all_called=False) as router:
        router.route(host="test").pass_through()
        router.devices = router.get(url__startswith=f"{settings.inventory_service_url}/devices")
        router.devices.respond(json={"items": [], "total": 0})
        router.route().respond(503)
        yield router


async def _report(path: str, **params) -> httpx.Response:
    now = datetime.now(timezone.utc)
    async with as_user(ADMIN, "admin") as client:
        resp = await client.get(
            path,
            params={
                "start": (now - timedelta(days=1)).isoformat(),
                "end": (now + timedelta(days=1)).isoformat(),
                **params,
            },
            headers={"Authorization": "Bearer token"},
        )
    assert resp.status_code == 200, resp.text
    return resp


async def _csv(section: str) -> list[dict]:
    text = (await _report("/reports/utilization.csv", section=section)).text
    return list(csv.DictReader(io.StringIO(text)))


@pytest.mark.parametrize("inventory_answers", [True, False])
async def test_the_report_names_a_device_by_its_current_name_else_the_kept_one(
    upstreams, inventory_answers, monkeypatch
):
    """FW exists and was renamed, VM is gone, NEW is gone and was never named, SW is a
    switch the wiring passed through, which no reservation holds."""
    now = datetime.now(timezone.utc)
    await insert({VM: "vm-new"}, S.COMPLETED, joined=now)
    rid = await insert(
        {FW: "fw-old", VM: "vm-old", NEW: None}, S.COMPLETED, joined=now - timedelta(days=9)
    )
    monkeypatch.setattr(
        "app.services.reporting_service._fetch_transit_devices", AsyncMock(return_value={rid: [SW]})
    )
    if inventory_answers:
        items = [{"id": str(FW), "name": "fw-now"}, {"id": str(SW), "name": "sw-now"}]
        upstreams.devices.respond(json={"items": items, "total": 2})
    else:
        upstreams.devices.respond(503)
    want = {
        str(FW): "fw-now" if inventory_answers else "fw-old",
        str(VM): "vm-new",
        str(NEW): "",
        str(SW): "sw-now" if inventory_answers else "",
    }

    # The activity section counts the hours after the ledger's start, of reserved devices.
    async with SessionLocal() as db:
        await db.execute(update(ActivityLedgerStart).values(started_at=now - timedelta(days=9)))
        await db.commit()
    reserved = {d: n for d, n in want.items() if d != str(SW)}

    body = (await _report("/reports/utilization")).json()
    for section in ("by_device", "by_device_purpose"):
        assert {b["device_id"]: b["device_name"] for b in body[section]} == want
    assert {b["id"]: b["name"] for b in body["activity"]["by_device"]} == reserved
    assert [b["owner_name"] for b in body["by_user_purpose"]] == ["booker"]
    for section in ("device", "device_purpose"):
        assert {r["device_id"]: r["device_name"] for r in await _csv(section)} == want
    rows = [r for r in await _csv("activity") if r["scope"] == "device"]
    assert {r["id"]: r["name"] for r in rows} == reserved


async def test_a_blank_current_name_does_not_hide_the_kept_one(upstreams):
    await insert({FW: "fw-01"}, S.COMPLETED)
    upstreams.devices.respond(json={"items": [{"id": str(FW), "name": " "}], "total": 1})
    body = (await _report("/reports/utilization")).json()
    assert body["by_device"][0]["device_name"] == "fw-01"


async def test_the_new_name_columns_are_last_and_neutralized(upstreams):
    """A reader of the columns by position finds every older one where it was."""
    rid = await insert({FW: "=cmd()"}, S.COMPLETED)
    async with SessionLocal() as db:
        await db.execute(
            update(Reservation).where(Reservation.id == rid).values(owner_name="+booker")
        )
        await db.commit()
    for section, column, value in (
        ("device", "device_name", "'=cmd()"),
        ("device_purpose", "device_name", "'=cmd()"),
        ("user_purpose", "owner_name", "'+booker"),
    ):
        (row,) = await _csv(section)
        assert list(row)[-1] == column
        assert row[column] == value


async def test_only_the_sections_with_device_rows_read_inventory(upstreams):
    await insert({FW: "fw-01"}, S.COMPLETED)
    asked = {}
    for section in "user device purpose user_purpose device_purpose purpose_suggested".split():
        before = upstreams.devices.call_count
        await _csv(section)
        asked[section] = upstreams.devices.call_count - before
    assert {s for s, calls in asked.items() if calls} == {"device", "device_purpose"}
    assert set(asked.values()) == {0, 1}
