"""Whatever step a create stops at, and whenever its reservation ends, the teardown of its
row removes the device the create made, or the row names what is still owed (issue #2674,
DYN-DESTROY-18, DYN-DESTROY-19, DYN-CREATE-33).

Every test drives the real message handler (`process_reservation_message`) with the real
ledger functions. Around them:

- `_Inventory` is inventory as its rules describe it (INV-DYN-4, -7, -16), reached by the
  real HTTP code through an httpx transport. The real service does the same in
  services/inventory/tests/test_instance_requests.py and its live suite;
- `_Hypervisor` remembers the machines that exist, named from the request id;
- a stop is an exception raised at a named step: `_Killed`, which nothing in the handler
  catches (the process is gone), or a lost connection, which nacks the message.
"""

import asyncio
import json
import uuid
from contextlib import ExitStack
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from app.database import Base
from app.models.dynamic_instance import DynamicInstance
from app.services import dynamic_instance_service as ledger
from app.services import nats_consumer
from app.services.nats_consumer import handle_reservation_event, process_reservation_message
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests._upstream_stub import StubUpstreamReader, always

pytestmark = pytest.mark.usefixtures("real_instance_request_close")

engine = create_async_engine(
    "sqlite+aiosqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
Session = async_sessionmaker(engine, expire_on_commit=False)

RES_ID, REQUEST_ID, USER_ID, TEMPLATE_ID, DRIVER_ID, HYPERVISOR_ID = (
    str(uuid.uuid4()) for _ in range(6)
)
TEMPLATE = {
    "id": TEMPLATE_ID,
    "driver_id": DRIVER_ID,
    "driver_sha256": "sha",
    "driver_filename": "r.zip",
    "connection_type": "Hypervisor",
    "hypervisor_id": HYPERVISOR_ID,
    "sections": [],
}
HYPERVISOR = {
    "id": HYPERVISOR_ID,
    "endpoint": "https://hv",
    "hypervisor_type": "mock",
    "secret_id": str(uuid.uuid4()),
    "enabled": True,
}

# The steps of a create, in their order. A name says what has just happened.
STEPS = [
    "row inserted",
    "machine asked for",
    "machine made",
    "ref recorded",
    "device asked for",
    "device stored, answer on its way",
    "device on the row",
    "row ACTIVE",
]


class _Killed(BaseException):
    """The process is gone. Not an Exception, so no handler of the code sees it."""


class _Inventory:
    def __init__(self):
        self.devices: dict[str, dict] = {}
        self.closed: set[str] = set()
        self.calls: list[str] = []
        self.close_answer = None  # a callable that replaces the close route

    def add(self, request_id: str | None, name: str) -> str:
        device_id = str(uuid.uuid4())
        self.devices[device_id] = {"id": device_id, "request_id": request_id, "name": name}
        return device_id

    def of(self, request_id: str) -> list[str]:
        return [i for i, d in self.devices.items() if d["request_id"] == request_id]

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/devices/internal":
            self.calls.append("create")
            request_id = json.loads(request.content)["request_id"]
            there = self.of(request_id)
            if not there and request_id in self.closed:
                return httpx.Response(410, json={"detail": "closed"})
            device_id = there[0] if there else self.add(request_id, "vm-1")
            return httpx.Response(201, json=self.devices[device_id])
        if path.endswith("/close"):
            self.calls.append("close")
            if self.close_answer is not None:
                return self.close_answer(request)
            request_id = path.split("/")[-2]
            self.closed.add(request_id)
            there = self.of(request_id)
            return httpx.Response(
                200, json={"request_id": request_id, "device_id": there[0] if there else None}
            )
        assert request.method == "DELETE", path
        self.calls.append("delete")
        device = self.devices.pop(path.split("/")[-2], None)
        if device is None:
            return httpx.Response(404, json={"detail": "Device not found"})
        self.closed.add(device["request_id"])
        return httpx.Response(204)


class _Hypervisor:
    def __init__(self):
        self.machines: set[str] = set()
        self.calls: list[str] = []
        self.fails: set[str] = set()

    def run(self, _path, action, context, method_kwargs=None, **_kwargs):
        self.calls.append(action)
        name = f"vm-{context['HERD_request_id']}"
        output = {"success": action not in self.fails}
        if output["success"] and action == "create_instance":
            self.machines.add(name)
            output |= {"instance_ref": name, "field_data": {}}
        if output["success"] and action == "destroy_instance":
            self.machines.discard(method_kwargs["instance_ref"] or name)
        return {"success": True, "output": output, "error": None, "duration_ms": 1}


class _Lab:
    def __init__(self):
        self.inventory = _Inventory()
        self.hypervisor = _Hypervisor()
        self.status = "PENDING_PROVISION"
        self.at: dict[str, list] = {}
        self.dead_letters: list[bytes] = []
        self.failures = AsyncMock()

    async def reached(self, step: str) -> None:
        """Run what the test put at the step, in a task of its own: another replica's work
        takes no part in this one's transaction."""
        for act in self.at.pop(step, []):
            await asyncio.create_task(act())

    def stop(self, step: str, how: type[BaseException]) -> None:
        async def act():
            raise how("stopped")

        self.at.setdefault(step, []).append(act)

    async def deliver(self, kind: str, delivered: int = 1, **fields) -> str:
        body = {"event": f"reservation.{kind}", "reservation_id": RES_ID, "user_id": USER_ID}
        body["dynamic_requests"] = [{"id": REQUEST_ID, "template_id": TEMPLATE_ID}]
        metadata = SimpleNamespace(num_delivered=delivered)
        msg = AsyncMock(data=json.dumps(body | fields).encode(), metadata=metadata, headers=None)
        js = AsyncMock()
        js.publish = AsyncMock(side_effect=lambda _s, data: self.dead_letters.append(data))
        transport = httpx.MockTransport(self.inventory.handle)
        async with httpx.AsyncClient(transport=transport) as client:
            reader = StubUpstreamReader(
                templates=always(TEMPLATE),
                hypervisors=always(HYPERVISOR),
                secrets=always({"password": "x"}),
                client=client,
            )
            handler = partial(handle_reservation_event, reader=reader)
            try:
                return await process_reservation_message(msg, js, handler, lambda: Session())
            except _Killed:
                return "killed"

    async def end(self) -> None:
        """The reservation is cancelled and its event is delivered until it is settled."""
        self.status = "CANCELLED"
        for delivered in range(1, 6):
            if await self.deliver("cancelled", delivered) != "nak":
                return

    async def row(self) -> DynamicInstance | None:
        async with Session() as db:
            return await db.scalar(select(DynamicInstance))

    async def assert_nothing_is_left(self) -> None:
        assert self.inventory.of(REQUEST_ID) == []
        assert self.hypervisor.machines == set()
        row = await self.row()
        assert row is None or row.status == "DESTROYED"


@pytest.fixture
async def lab():
    """The handler with its peers replaced and every step of a create reported."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    lab = _Lab()

    async def verify(event_data, client):
        rule = nats_consumer._EVENT_CORROBORATION_RULES[event_data["event"]]
        verified = rule(lab.status, event_data)
        return nats_consumer.ReservationEventVerification(verified, lab.status, "")

    def reporting(module, name, step):
        real = getattr(module, name)

        async def wrapped(*args, **kwargs):
            answer = await real(*args, **kwargs)
            await lab.reached(step)
            return answer

        return patch.object(module, name, wrapped)

    real_create = nats_consumer._create_dynamic_device
    real_step = nats_consumer._run_recipe_step

    async def create_device(*args, **kwargs):
        await lab.reached("device asked for")
        device = await real_create(*args, **kwargs)
        await lab.reached("device stored, answer on its way")
        return device

    async def recipe_step(db, hypervisor_id, template, action, *args, **kwargs):
        if action == "create_instance":
            await lab.reached("machine asked for")
        result = await real_step(db, hypervisor_id, template, action, *args, **kwargs)
        if action == "create_instance":
            await lab.reached("machine made")
        return result

    with ExitStack() as stack:
        for p in (
            patch("app.services.driver_loader.load_driver", new=AsyncMock(return_value="/r")),
            patch("app.services.driver_sandbox.execute_driver_method", new=lab.hypervisor.run),
            patch.object(nats_consumer, "_verify_reservation_event", verify),
            patch.object(nats_consumer, "_post_provision_result_best_effort", AsyncMock()),
            patch.object(nats_consumer, "_maybe_post_provision_failure", lab.failures),
            patch.object(nats_consumer, "_create_dynamic_device", create_device),
            patch.object(nats_consumer, "_run_recipe_step", recipe_step),
            reporting(ledger, "insert_or_get_creating", "row inserted"),
            reporting(ledger, "set_instance_ref", "ref recorded"),
            reporting(ledger, "record_device", "device on the row"),
            reporting(ledger, "mark_active", "row ACTIVE"),
        ):
            stack.enter_context(p)
        yield lab
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


# --- the table: where a create stops, and when its reservation ends -------------------


@pytest.mark.parametrize("again", ["never", "while it is wanted", "after the end"])
@pytest.mark.parametrize("how", [_Killed, ConnectionError])
@pytest.mark.parametrize("step", STEPS)
async def test_a_create_that_stopped_is_undone_by_the_end_of_its_reservation(lab, step, how, again):
    lab.stop(step, how)
    assert await lab.deliver("provision_requested") in ("killed", "nak")
    assert step not in lab.at, "the create never reached the step"
    if again == "while it is wanted":
        assert await lab.deliver("provision_requested", 2) == "ack"
        assert (await lab.row()).status == "ACTIVE"
        assert len(lab.inventory.of(REQUEST_ID)) == 1
    if again == "after the end":
        lab.status = "CANCELLED"
        assert await lab.deliver("provision_requested", 2) == "ack"
    await lab.end()
    assert (await lab.row()).status == "DESTROYED"
    await lab.assert_nothing_is_left()


# A teardown on another replica runs whole while the recipe's create_instance is under way,
# finds no machine, and retires the row; the create then stops before it can undo what it
# made. Nothing holds the two apart (docs/specs/dynamic-resources.md, section 13).
_MACHINE_OVERTAKEN = {("machine asked for", "machine made"), ("machine asked for", "ref recorded")}


@pytest.mark.parametrize("how", [_Killed, ConnectionError, None])
@pytest.mark.parametrize(
    "teardown_at, stop_at",
    [
        (first, last)
        for i, first in enumerate(STEPS)
        for last in STEPS[i:]
        if (first, last) not in _MACHINE_OVERTAKEN
    ],
)
async def test_a_teardown_beside_a_create_leaves_nothing(lab, teardown_at, stop_at, how):
    """The reservation ends and its teardown runs whole at one step of a create that goes
    on, and stops at a later step or not at all. No terminal event comes after it."""
    lab.at[teardown_at] = [lab.end]
    if how is not None:
        lab.stop(stop_at, how)
    await lab.deliver("provision_requested")
    await lab.deliver("provision_requested", 2)
    if teardown_at == "row inserted":
        # The row is listed and retired before anything is made.
        assert lab.inventory.calls.count("create") == 0
    await lab.assert_nothing_is_left()


async def test_a_create_refused_by_a_closed_request_undoes_its_machine(lab):
    """The teardown has closed the request and then stopped: the create that goes on gets
    no device, destroys its machine, and reports no failure; the event is not dead-lettered."""
    lab.inventory.closed.add(REQUEST_ID)
    assert await lab.deliver("provision_requested") == "ack"
    assert lab.hypervisor.machines == set()
    assert lab.inventory.devices == {}
    assert (await lab.row()).status == "CREATING"
    assert lab.dead_letters == []
    lab.failures.assert_not_awaited()
    await lab.end()
    await lab.assert_nothing_is_left()


# --- the ask fails closed -------------------------------------------------------------


def _json(status, body):
    return lambda request: httpx.Response(status, json=body)


def _raises(error):
    def answer(request):
        raise error

    return answer


_NO_ANSWERS = {
    "500": _json(500, {}),
    "404": _json(404, {"detail": "Not Found"}),
    "403": _json(403, {"detail": "Invalid internal token"}),
    "405": _json(405, {}),
    "409": _json(409, {}),
    "204": lambda request: httpx.Response(204),
    "201 with an answer": _json(201, {"request_id": REQUEST_ID, "device_id": None}),
    "not json": lambda request: httpx.Response(200, text="<html>"),
    "a list": _json(200, []),
    "an empty object": _json(200, {}),
    "no device_id": _json(200, {"request_id": REQUEST_ID}),
    "no request_id": _json(200, {"device_id": None}),
    "another request": _json(200, {"request_id": str(uuid.uuid4()), "device_id": None}),
    "a device that is no id": _json(200, {"request_id": REQUEST_ID, "device_id": "vm-1"}),
    "a device that is a number": _json(200, {"request_id": REQUEST_ID, "device_id": 7}),
    "connection refused": _raises(httpx.ConnectError("refused")),
    "too slow": _raises(httpx.ReadTimeout("slow")),
}


@pytest.mark.parametrize("answer", _NO_ANSWERS.values(), ids=_NO_ANSWERS)
async def test_no_answer_about_the_device_is_never_read_as_no_device(lab, answer):
    """Nothing is destroyed or deleted, the row stays as it is, and the event comes again;
    once inventory answers, nothing is left."""
    lab.stop("device stored, answer on its way", _Killed)
    await lab.deliver("provision_requested")
    machines, calls = set(lab.hypervisor.machines), len(lab.hypervisor.calls)
    lab.status = "CANCELLED"
    lab.inventory.close_answer = answer
    assert await lab.deliver("cancelled") == "nak"
    assert len(lab.inventory.of(REQUEST_ID)) == 1
    assert "delete" not in lab.inventory.calls
    assert (lab.hypervisor.machines, len(lab.hypervisor.calls)) == (machines, calls)
    row = await lab.row()
    assert (row.status, row.device_id) == ("CREATING", None)

    lab.inventory.close_answer = None
    assert await lab.deliver("cancelled", 2) == "ack"
    await lab.assert_nothing_is_left()


async def test_an_ask_that_never_ends_is_given_up(lab, monkeypatch):
    from app.services import instance_device

    monkeypatch.setattr(instance_device, "INTERNAL_READ_DEADLINE_SECONDS", 0.01)
    client = AsyncMock()
    client.post = lambda *args, **kwargs: asyncio.Event().wait()
    with pytest.raises(nats_consumer.TransientUpstreamError, match="TimeoutError"):
        await instance_device.close_instance_request(client, REQUEST_ID)


async def test_the_ask_carries_the_token_and_ten_seconds():
    from app.services.instance_device import close_instance_request, settings

    sent = []

    def handle(request):
        sent.append(request)
        return httpx.Response(200, json={"request_id": REQUEST_ID, "device_id": None})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        assert await close_instance_request(client, uuid.UUID(REQUEST_ID)) is None
    [request] = sent
    assert (request.method, request.url.path) == (
        "POST",
        f"/devices/internal/requests/{REQUEST_ID}/close",
    )
    assert request.headers["X-Internal-Token"] == settings.internal_api_token
    assert set(request.extensions["timeout"].values()) == {10.0}


# --- what a teardown never touches ----------------------------------------------------


async def test_only_this_requests_device_is_deleted(lab):
    """Whatever it is called: a device of another request of the same reservation, one of
    another reservation, and one added by hand stay; this request's goes, renamed or not."""
    others = [
        lab.inventory.add(str(uuid.uuid4()), f"vm-{RES_ID[:8]}-2"),
        lab.inventory.add(str(uuid.uuid4()), f"vm-{RES_ID[:8]}-1 (copy)"),
        lab.inventory.add(None, f"vm-{REQUEST_ID}"),
    ]
    lab.stop("device stored, answer on its way", _Killed)
    await lab.deliver("provision_requested")
    [own] = lab.inventory.of(REQUEST_ID)
    lab.inventory.devices[own]["name"] = "Renamed by an administrator"
    await lab.end()
    assert sorted(lab.inventory.devices) == sorted(others)
    await lab.assert_nothing_is_left()


@pytest.mark.parametrize("step", STEPS)
async def test_an_edit_that_names_the_device_waits_until_the_instance_is_active(lab, step):
    """`reservation.updated` takes a machine off a running reservation. At any step before
    the row is ACTIVE the create is still to succeed, and nothing of it is touched."""

    async def taken_off():
        row = await lab.row()
        named = [str(row.device_id)] if row.device_id else lab.inventory.of(REQUEST_ID)
        await lab.deliver("updated", removed_device_ids=named)

    lab.at[step] = [taken_off]
    assert await lab.deliver("provision_requested") == "ack"
    row = await lab.row()
    if step == "row ACTIVE":
        assert row.status == "DESTROYED"
        await lab.assert_nothing_is_left()
    else:
        assert row.status == "ACTIVE"
        assert lab.inventory.of(REQUEST_ID) == [str(row.device_id)]
        assert len(lab.hypervisor.machines) == 1
        assert "close" not in lab.inventory.calls


# --- what stays owed is on the row ----------------------------------------------------


@pytest.mark.parametrize("failing", ["login", "destroy_instance"])
async def test_a_teardown_that_cannot_destroy_leaves_a_row_that_names_the_device(lab, failing):
    """The machine may still exist, so its device stays, and the row names it: a teardown
    run again finishes both."""
    lab.stop("device stored, answer on its way", _Killed)
    await lab.deliver("provision_requested")
    lab.hypervisor.fails = {failing}
    await lab.end()
    row = await lab.row()
    assert row.status == "CREATING"
    assert lab.inventory.of(REQUEST_ID) == [str(row.device_id)]

    lab.hypervisor.fails = set()
    await lab.end()
    await lab.assert_nothing_is_left()


async def test_a_device_stored_after_the_named_one_was_deleted_is_found(lab):
    """An administrator deletes the device of a create that stopped, and the event comes
    again: inventory stores another, and the create stops once more before the row names
    it. The row names the first one, which is gone."""
    lab.stop("device on the row", _Killed)
    await lab.deliver("provision_requested")
    [first] = lab.inventory.of(REQUEST_ID)
    del lab.inventory.devices[first]
    lab.stop("device stored, answer on its way", _Killed)
    await lab.deliver("provision_requested", 2)
    [second] = lab.inventory.of(REQUEST_ID)
    assert str((await lab.row()).device_id) == first != second
    await lab.end()
    assert str((await lab.row()).device_id) == second
    await lab.assert_nothing_is_left()


async def test_the_found_device_is_logged_by_id(lab, caplog):
    lab.stop("device stored, answer on its way", _Killed)
    await lab.deliver("provision_requested")
    [device_id] = lab.inventory.of(REQUEST_ID)
    with caplog.at_level("WARNING"):
        await lab.end()
    [record] = [
        r
        for r in caplog.records
        if getattr(r, "action", "") == "dynamic_instance_unrecorded_device"
    ]
    assert (record.request_id, record.reservation_id, record.device_id, record.recorded) == (
        REQUEST_ID,
        RES_ID,
        device_id,
        True,
    )


async def test_a_row_retired_while_its_device_was_asked_for_ends_the_teardown(lab):
    lab.stop("device stored, answer on its way", _Killed)
    await lab.deliver("provision_requested")
    [device_id] = lab.inventory.of(REQUEST_ID)

    def retired_meanwhile(request):
        return httpx.Response(200, json={"request_id": REQUEST_ID, "device_id": device_id})

    real = ledger.record_device

    async def record(db, request_id, found):
        async with Session() as other:
            await ledger.mark_destroyed(
                other, request_id, instance_ref=f"vm-{REQUEST_ID}", device_id=None
            )
        return await real(db, request_id, found)

    lab.inventory.close_answer = retired_meanwhile
    calls = len(lab.hypervisor.calls)
    with patch("app.services.instance_device.record_device", record):
        await lab.end()
    row = await lab.row()
    assert (row.status, row.device_id) == ("DESTROYED", None)
    assert len(lab.hypervisor.calls) == calls


# --- what does not change -------------------------------------------------------------


async def test_a_create_and_a_teardown_in_which_nothing_went_wrong(lab):
    """The calls of both, and the ledger's writes: the create writes its row once more
    (the device, before ACTIVE); the teardown asks nothing it did not ask before."""
    writes: list[str] = []

    def count(conn, cursor, statement, *args):
        if "dynamic_instances" in statement and not statement.startswith("SELECT"):
            writes.append(statement.split()[0])

    event.listen(engine.sync_engine, "before_cursor_execute", count)
    try:
        assert await lab.deliver("provision_requested") == "ack"
        assert lab.inventory.calls == ["create"]
        assert lab.hypervisor.calls == ["login", "create_instance", "logout"]
        assert writes == ["INSERT", "UPDATE", "UPDATE", "UPDATE"]
        writes.clear()
        await lab.end()
        assert lab.inventory.calls == ["create", "delete"]
        assert lab.hypervisor.calls[3:] == ["login", "destroy_instance", "logout"]
        assert writes == ["UPDATE"]
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", count)


@pytest.mark.parametrize("live", [True, False])
async def test_naming_a_device_is_a_compare_and_swap_on_a_live_row(lab, live):
    async with Session() as db:
        await ledger.insert_or_get_creating(db, REQUEST_ID, RES_ID, TEMPLATE_ID, HYPERVISOR_ID)
        if not live:
            await ledger.mark_destroyed(db, REQUEST_ID, instance_ref=None, device_id=None)
        device_id = uuid.uuid4()
        assert await ledger.record_device(db, REQUEST_ID, device_id) is live
        assert await ledger.record_device(db, uuid.uuid4(), device_id) is False
    row = await lab.row()
    assert row.device_id == (device_id if live else None)
    assert row.status == ("CREATING" if live else "DESTROYED")
