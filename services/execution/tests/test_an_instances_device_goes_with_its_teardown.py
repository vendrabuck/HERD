"""Whatever step a create stops at, and whenever its reservation ends, the teardown of its
row removes the device the create made, or the row names what is still owed (issue #2674,
DYN-DESTROY-18, DYN-DESTROY-19, DYN-CREATE-33).

Every test drives the real message handler with peers that remember what exists
(tests/_instance_lab.py).
"""

import asyncio
import uuid
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from app.database import Base
from app.services import dynamic_instance_service as ledger
from app.services import nats_consumer
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests._instance_lab import HYPERVISOR_ID, STEPS, TEMPLATE_ID, Killed, Lab, handling

pytestmark = pytest.mark.usefixtures("real_instance_request_close")

engine = create_async_engine(
    "sqlite+aiosqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
Session = async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture
async def lab():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    with handling(Lab(Session)) as lab:
        yield lab
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


# --- the table: where a create stops, and when its reservation ends -------------------


@pytest.mark.parametrize("again", ["never", "while it is wanted", "after the end"])
@pytest.mark.parametrize("how", [Killed, ConnectionError])
@pytest.mark.parametrize("step", STEPS)
async def test_a_create_that_stopped_is_undone_by_the_end_of_its_reservation(lab, step, how, again):
    lab.stop(step, how)
    assert await lab.deliver("provision_requested") in ("killed", "nak")
    assert step not in lab.at, "the create never reached the step"
    if again == "while it is wanted":
        assert await lab.deliver("provision_requested", 2) == "ack"
        assert (await lab.row()).status == "ACTIVE"
        assert len(lab.inventory.of(lab.request_id)) == 1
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


@pytest.mark.parametrize("how", [Killed, ConnectionError, None])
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
    lab.inventory.closed.add(lab.request_id)
    assert await lab.deliver("provision_requested") == "ack"
    assert lab.hypervisor.machines == set()
    assert lab.inventory.devices == {}
    assert (await lab.row()).status == "CREATING"
    assert lab.dead_letters == []
    lab.failures.assert_not_awaited()
    await lab.end()
    await lab.assert_nothing_is_left()


# --- the ask fails closed -------------------------------------------------------------


OWN = "the request that was asked about"


def _json(status, body):
    def answer(request):
        asked = request.url.path.split("/")[-2]
        about_it = isinstance(body, dict) and body.get("request_id") == OWN
        return httpx.Response(status, json=body | {"request_id": asked} if about_it else body)

    return answer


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
    "201 with an answer": _json(201, {"request_id": OWN, "device_id": None}),
    "not json": lambda request: httpx.Response(200, text="<html>"),
    "a list": _json(200, []),
    "an empty object": _json(200, {}),
    "no device_id": _json(200, {"request_id": OWN}),
    "no request_id": _json(200, {"device_id": None}),
    "another request": _json(200, {"request_id": str(uuid.uuid4()), "device_id": None}),
    "a device that is no id": _json(200, {"request_id": OWN, "device_id": "vm-1"}),
    "a device that is a number": _json(200, {"request_id": OWN, "device_id": 7}),
    "connection refused": _raises(httpx.ConnectError("refused")),
    "too slow": _raises(httpx.ReadTimeout("slow")),
}


@pytest.mark.parametrize("answer", _NO_ANSWERS.values(), ids=_NO_ANSWERS)
async def test_no_answer_about_the_device_is_never_read_as_no_device(lab, answer):
    """Nothing is destroyed or deleted, the row stays as it is, and the event comes again;
    once inventory answers, nothing is left."""
    lab.stop("device stored, answer on its way", Killed)
    await lab.deliver("provision_requested")
    machines, calls = set(lab.hypervisor.machines), len(lab.hypervisor.calls)
    lab.status = "CANCELLED"
    lab.inventory.close_answer = answer
    assert await lab.deliver("cancelled") == "nak"
    assert len(lab.inventory.of(lab.request_id)) == 1
    assert "delete" not in lab.inventory.calls
    assert (lab.hypervisor.machines, len(lab.hypervisor.calls)) == (machines, calls)
    row = await lab.row()
    assert (row.status, row.device_id) == ("CREATING", None)

    lab.inventory.close_answer = None
    assert await lab.deliver("cancelled", 2) == "ack"
    await lab.assert_nothing_is_left()


@pytest.mark.parametrize("answer", _NO_ANSWERS.values(), ids=_NO_ANSWERS)
async def test_no_answer_about_the_device_is_a_transient_error(answer):
    from app.services.instance_device import close_instance_request

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        with pytest.raises(nats_consumer.TransientUpstreamError):
            await close_instance_request(client, uuid.uuid4())


async def test_an_ask_that_never_ends_is_given_up(monkeypatch):
    from app.services import instance_device

    monkeypatch.setattr(instance_device, "INTERNAL_READ_DEADLINE_SECONDS", 0.01)
    client = AsyncMock()
    client.post = lambda *args, **kwargs: asyncio.Event().wait()
    with pytest.raises(nats_consumer.TransientUpstreamError, match="TimeoutError"):
        await instance_device.close_instance_request(client, uuid.uuid4())


async def test_the_ask_carries_the_token_and_ten_seconds():
    from app.services.instance_device import close_instance_request, settings

    request_id, sent = str(uuid.uuid4()), []

    def handle(request):
        sent.append(request)
        return httpx.Response(200, json={"request_id": request_id, "device_id": None})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        assert await close_instance_request(client, uuid.UUID(request_id)) is None
    [request] = sent
    assert (request.method, request.url.path) == (
        "POST",
        f"/devices/internal/requests/{request_id}/close",
    )
    assert request.headers["X-Internal-Token"] == settings.internal_api_token
    assert set(request.extensions["timeout"].values()) == {10.0}


# --- what a teardown never touches ----------------------------------------------------


async def test_only_this_requests_device_is_deleted(lab):
    """Whatever it is called: a device of another request of the same reservation, one of
    another reservation, and one added by hand stay; this request's goes, renamed or not."""
    others = [
        lab.inventory.add(str(uuid.uuid4()), f"vm-{lab.reservation_id[:8]}-2"),
        lab.inventory.add(str(uuid.uuid4()), f"vm-{lab.reservation_id[:8]}-1 (copy)"),
        lab.inventory.add(None, f"vm-{lab.request_id}"),
    ]
    lab.stop("device stored, answer on its way", Killed)
    await lab.deliver("provision_requested")
    [own] = lab.inventory.of(lab.request_id)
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
        named = [str(row.device_id)] if row.device_id else lab.inventory.of(lab.request_id)
        await lab.deliver("updated", removed_device_ids=named)

    lab.at[step] = [taken_off]
    assert await lab.deliver("provision_requested") == "ack"
    row = await lab.row()
    if step == "row ACTIVE":
        assert row.status == "DESTROYED"
        await lab.assert_nothing_is_left()
    else:
        assert row.status == "ACTIVE"
        assert lab.inventory.of(lab.request_id) == [str(row.device_id)]
        assert len(lab.hypervisor.machines) == 1
        assert "close" not in lab.inventory.calls


# --- what stays owed is on the row ----------------------------------------------------


@pytest.mark.parametrize("failing", ["login", "destroy_instance"])
async def test_a_teardown_that_cannot_destroy_leaves_a_row_that_names_the_device(lab, failing):
    """The machine may still exist, so its device stays, and the row names it: a teardown
    run again finishes both."""
    lab.stop("device stored, answer on its way", Killed)
    await lab.deliver("provision_requested")
    lab.hypervisor.fails = {failing}
    await lab.end()
    row = await lab.row()
    assert row.status == "CREATING"
    assert lab.inventory.of(lab.request_id) == [str(row.device_id)]

    lab.hypervisor.fails = set()
    await lab.end()
    await lab.assert_nothing_is_left()


async def test_a_device_stored_after_the_named_one_was_deleted_is_found(lab):
    """An administrator deletes the device of a create that stopped, and the event comes
    again: inventory stores another, and the create stops once more before the row names
    it. The row names the first one, which is gone."""
    lab.stop("device on the row", Killed)
    await lab.deliver("provision_requested")
    [first] = lab.inventory.of(lab.request_id)
    del lab.inventory.devices[first]
    lab.stop("device stored, answer on its way", Killed)
    await lab.deliver("provision_requested", 2)
    [second] = lab.inventory.of(lab.request_id)
    assert str((await lab.row()).device_id) == first != second
    await lab.end()
    assert str((await lab.row()).device_id) == second
    await lab.assert_nothing_is_left()


async def test_the_found_device_is_logged_by_id(lab, caplog):
    lab.stop("device stored, answer on its way", Killed)
    await lab.deliver("provision_requested")
    [device_id] = lab.inventory.of(lab.request_id)
    with caplog.at_level("WARNING"):
        await lab.end()
    [record] = [
        r
        for r in caplog.records
        if getattr(r, "action", "") == "dynamic_instance_unrecorded_device"
    ]
    assert (record.request_id, record.reservation_id, record.device_id, record.recorded) == (
        lab.request_id,
        lab.reservation_id,
        device_id,
        True,
    )


async def test_a_row_retired_while_its_device_was_asked_for_ends_the_teardown(lab):
    lab.stop("device stored, answer on its way", Killed)
    await lab.deliver("provision_requested")
    [device_id] = lab.inventory.of(lab.request_id)

    def retired_meanwhile(request):
        return httpx.Response(200, json={"request_id": lab.request_id, "device_id": device_id})

    real = ledger.record_device

    async def record(db, request_id, found):
        async with Session() as other:
            await ledger.mark_destroyed(
                other, request_id, instance_ref=f"vm-{lab.request_id}", device_id=None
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
        await ledger.insert_or_get_creating(
            db, lab.request_id, lab.reservation_id, TEMPLATE_ID, HYPERVISOR_ID
        )
        if not live:
            await ledger.mark_destroyed(db, lab.request_id, instance_ref=None, device_id=None)
        device_id = uuid.uuid4()
        assert await ledger.record_device(db, lab.request_id, device_id) is live
        assert await ledger.record_device(db, uuid.uuid4(), device_id) is False
    row = await lab.row()
    assert row.device_id == (device_id if live else None)
    assert row.status == ("CREATING" if live else "DESTROYED")
