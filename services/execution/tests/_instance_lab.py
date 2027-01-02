"""A create of a dynamic instance and its teardown, with peers that remember what exists
(issue #2674): for test_an_instances_device_goes_with_its_teardown.py and its live suite.

`Lab.deliver` drives the real message handler (`process_reservation_message`) with the real
ledger functions on the sessions the lab is given. Around them:

- `Inventory` is inventory as its rules describe it (INV-DYN-4, -7, -16), reached by the
  real HTTP code through an httpx transport. The real service does the same in
  services/inventory/tests/test_instance_requests.py and its live suite;
- `Hypervisor` remembers the machines that exist, named from the request id;
- a stop is an exception raised at a named step: `Killed`, which nothing in the handler
  catches (the process is gone), or a lost connection, which nacks the message.
"""

import asyncio
import json
import uuid
from contextlib import ExitStack, contextmanager
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from app.models.dynamic_instance import DynamicInstance
from app.services import dynamic_instance_service as ledger
from app.services import nats_consumer
from app.services.nats_consumer import handle_reservation_event, process_reservation_message
from sqlalchemy import select

from tests._upstream_stub import StubUpstreamReader, always

USER_ID, TEMPLATE_ID, DRIVER_ID, HYPERVISOR_ID = (str(uuid.uuid4()) for _ in range(4))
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


class Killed(BaseException):
    """The process is gone. Not an Exception, so no handler of the code sees it."""


class Inventory:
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


class Hypervisor:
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


class Lab:
    def __init__(self, sessions):
        self.sessions = sessions
        self.reservation_id, self.request_id = str(uuid.uuid4()), str(uuid.uuid4())
        self.inventory = Inventory()
        self.hypervisor = Hypervisor()
        self.status = "PENDING_PROVISION"
        self.at: dict[str, list] = {}
        self.dead_letters: list[bytes] = []
        self.failures = AsyncMock()

    async def pause(self) -> None:
        """What a request waits before it is served, and its answer after. Nothing here."""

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
        body = {
            "event": f"reservation.{kind}",
            "reservation_id": self.reservation_id,
            "user_id": USER_ID,
        }
        body["dynamic_requests"] = [{"id": self.request_id, "template_id": TEMPLATE_ID}]
        metadata = SimpleNamespace(num_delivered=delivered)
        msg = AsyncMock(data=json.dumps(body | fields).encode(), metadata=metadata, headers=None)
        js = AsyncMock()
        js.publish = AsyncMock(side_effect=lambda _s, data: self.dead_letters.append(data))

        async def handle(request):
            await self.pause()
            answer = self.inventory.handle(request)
            await self.pause()
            return answer

        transport = httpx.MockTransport(handle)
        async with httpx.AsyncClient(transport=transport) as client:
            reader = StubUpstreamReader(
                templates=always(TEMPLATE),
                hypervisors=always(HYPERVISOR),
                secrets=always({"password": "x"}),
                client=client,
            )
            handler = partial(handle_reservation_event, reader=reader)
            try:
                return await process_reservation_message(msg, js, handler, self.sessions)
            except Killed:
                return "killed"

    async def end(self) -> None:
        """The reservation is cancelled and its event is delivered until it is settled."""
        self.status = "CANCELLED"
        for delivered in range(1, 6):
            if await self.deliver("cancelled", delivered) != "nak":
                return

    async def row(self) -> DynamicInstance | None:
        async with self.sessions() as db:
            return await db.scalar(
                select(DynamicInstance).where(
                    DynamicInstance.request_id == uuid.UUID(self.request_id)
                )
            )

    async def assert_nothing_is_left(self) -> None:
        assert self.inventory.of(self.request_id) == []
        assert self.hypervisor.machines == set()
        row = await self.row()
        assert row is None or row.status == "DESTROYED"


@contextmanager
def handling(lab: Lab):
    """The handler with its peers replaced and every step of a create reported to the lab."""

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
