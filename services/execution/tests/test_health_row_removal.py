"""A health row does not outlive its device (issue #2134, OPS-POLL-4, OPS-POLL-7,
OPS-POLL-8, OPS-POLL-15).

Each test runs the real tick (`run_tick`) with inventory answered at the HTTP level, so
every row of the answer table goes through the production reads: the single device read
(`GET /devices/{device_id}/internal`) and the batch read that says which devices exist
(`POST /internal/devices/batch`). Another device's row, not due, sits in the table
throughout and must come out as it went in.
"""

import asyncio
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import httpx
import pytest
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.device_health_status import DeviceHealthStatus
from app.models.execution_run import ExecutionRun
from app.models.outbox import OutboxEvent
from app.routers.health import require_admin
from app.services import device_absence, health_scheduler
from app.services.device_absence import devices_absent_from_inventory
from app.services.health_scheduler import (
    CLAIM_WINDOW,
    TIER_IN_USE,
    apply_tier_transition,
    fire_poll,
    run_tick,
)
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._driver_audit import record_extras

pytestmark = pytest.mark.asyncio

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)

_RealAsyncClient = httpx.AsyncClient

TOKEN = "health-row-token"
# Text of an upstream body that must reach no row, no answer, and no log line.
BODY_TEXT = "UPSTREAM-BODY-TEXT"
OTHER_DEVICE = uuid.uuid4()
OTHER_NEXT_POLL = datetime(2099, 1, 1, tzinfo=timezone.utc)
DEVICE_NOT_FOUND = httpx.Response(404, json={"detail": "Device not found"})


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


class Inventory:
    """Inventory at the HTTP level. `device` and `batch` are each a response, an
    exception to raise, or a callable of the request; `batch` None answers truthfully
    from `existing`."""

    def __init__(self):
        self.device = DEVICE_NOT_FOUND
        self.batch = None
        self.existing: set[uuid.UUID] = {OTHER_DEVICE}
        self.device_reads: list[str] = []
        self.batches: list[list[str]] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["x-internal-token"] == TOKEN
        assert "authorization" not in request.headers
        if request.url.path == "/internal/devices/batch":
            assert request.method == "POST"
            asked = json.loads(request.content)["device_ids"]
            self.batches.append(asked)
            answer = self.batch
            if answer is None:
                return httpx.Response(200, json=[_entry(d) for d in asked if self._has(d)])
        elif request.url.path.startswith("/devices/"):
            assert request.method == "GET"
            self.device_reads.append(request.url.path)
            answer = self.device
        else:
            return httpx.Response(404, json={"detail": BODY_TEXT})
        if callable(answer):
            answer = await answer(request)
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer.status_code, content=answer.content, headers=answer.headers)

    def _has(self, device_id: str) -> bool:
        return uuid.UUID(device_id) in self.existing


def _entry(device_id) -> dict:
    return {
        "id": str(device_id),
        "name": "sw1",
        "connection_type": "Management Port Only",
        "status": "AVAILABLE",
    }


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    health_scheduler._registry.clear()
    health_scheduler._registry_last_refresh = None
    health_scheduler._template_cache.clear()
    async with TestSessionLocal() as db:
        db.add(
            DeviceHealthStatus(
                device_id=OTHER_DEVICE,
                last_status="HEALTHY",
                poll_tier=TIER_IN_USE,
                next_poll_at=OTHER_NEXT_POLL,
            )
        )
        await db.commit()
    yield
    async with TestSessionLocal() as db:
        other = await db.get(DeviceHealthStatus, OTHER_DEVICE)
        assert other is not None, "another device's row was removed"
        assert (other.last_status, other.poll_tier, _as_utc(other.next_poll_at)) == (
            "HEALTHY",
            TIER_IN_USE,
            OTHER_NEXT_POLL,
        )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    health_scheduler._registry.clear()


@pytest.fixture
def inventory(monkeypatch):
    fake = Inventory()
    monkeypatch.setattr(settings, "internal_api_token", TOKEN)
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda *args, **kwargs: _RealAsyncClient(
            *args, transport=httpx.MockTransport(fake), **kwargs
        ),
    )
    monkeypatch.setattr(health_scheduler, "_refresh_registry_if_due", AsyncMock())
    return fake


async def _due_row(*, registered: bool, failures: int = 0) -> uuid.UUID:
    device_id = uuid.uuid4()
    async with TestSessionLocal() as db:
        db.add(
            DeviceHealthStatus(
                device_id=device_id,
                last_status="HEALTHY",
                consecutive_failures=failures,
                next_poll_at=datetime.now(timezone.utc) - timedelta(seconds=10),
            )
        )
        await db.commit()
    if registered:
        health_scheduler._registry[device_id] = 60
    return device_id


async def _row(device_id: uuid.UUID) -> DeviceHealthStatus | None:
    async with TestSessionLocal() as db:
        return await db.get(DeviceHealthStatus, device_id)


async def _count(model) -> int:
    async with TestSessionLocal() as db:
        return len((await db.execute(select(model))).scalars().all())


async def _admin_list() -> dict:
    async def _db():
        async with TestSessionLocal() as session:
            yield session

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[require_admin] = lambda: {"sub": str(uuid.uuid4()), "role": "admin"}
    try:
        async with _RealAsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            resp = await client.get("/device-health")
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 200, resp.text
    return resp.json()


def _actions(caplog, action: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if getattr(r, "action", None) == action]


# --- The definite absence ---


@pytest.mark.parametrize("registered", [True, False], ids=["registered", "left_the_registry"])
async def test_the_row_of_a_deleted_device_is_removed_at_its_next_poll(
    inventory, caplog, registered
):
    """Whether the cached registry still lists the device or not, the poll that finds it
    absent removes the row: the admin list neither returns nor counts it. The failure
    count sits one below the threshold, so a poll recorded as failed would have staged a
    health event."""
    device_id = await _due_row(
        registered=registered, failures=settings.health_poll_max_consecutive_failures - 1
    )
    assert (await _admin_list())["total"] == 2

    with caplog.at_level(logging.INFO):
        await run_tick(TestSessionLocal, client=None)

    body = await _admin_list()
    assert [item["device_id"] for item in body["items"]] == [str(OTHER_DEVICE)]
    assert body["total"] == 1
    assert inventory.batches == [[str(device_id)]]
    assert inventory.device_reads == ([f"/devices/{device_id}/internal"] if registered else [])
    assert await _count(OutboxEvent) == 0
    assert await _count(ExecutionRun) == 0

    (record,) = _actions(caplog, "health_row_removed")
    assert record.levelno == logging.INFO
    assert record.getMessage() == (
        f"health_row_removed: device {device_id} does not exist in inventory"
    )
    assert record_extras(record) == {
        "action": "health_row_removed",
        "device_id": str(device_id),
        "reason": "device_absent",
    }
    assert not _actions(caplog, "health_poll_failed")


async def test_one_tick_asks_once_for_every_row_that_left_the_registry(inventory):
    """Three rows the registry does not list, one of them of a device that exists (no
    poll interval): one batch read, two removals, one row deferred."""
    gone = [await _due_row(registered=False) for _ in range(2)]
    kept = await _due_row(registered=False)
    inventory.existing.add(kept)
    before = datetime.now(timezone.utc)

    await run_tick(TestSessionLocal, client=None)

    (asked,) = inventory.batches
    assert sorted(asked) == sorted(str(d) for d in [*gone, kept])
    assert [await _row(d) for d in gone] == [None, None]
    row = await _row(kept)
    refresh = timedelta(seconds=settings.health_poll_registry_refresh_seconds)
    assert before + refresh <= _as_utc(row.next_poll_at) <= datetime.now(timezone.utc) + refresh
    assert (row.last_status, row.consecutive_failures, row.last_polled_at) == ("HEALTHY", 0, None)


async def test_a_tick_with_no_absent_device_asks_nothing(inventory):
    """Neither an empty tick nor a poll whose device read answers costs the batch read."""
    await run_tick(TestSessionLocal, client=None)
    device_id = await _due_row(registered=True)
    inventory.device = httpx.Response(503, json={"detail": BODY_TEXT})
    await run_tick(TestSessionLocal, client=None)
    assert inventory.batches == []
    assert await _row(device_id) is not None


# --- Every other answer keeps the row ---

TOO_DEEP = "[" * 200_000 + "]" * 200_000

# What the batch read can answer that does not say "this device does not exist", with
# the reason its log line gives.
UNCONFIRMED = {
    "route_missing": (httpx.Response(404, json={"detail": "Not Found"}), "status 404"),
    "gateway_404": (httpx.Response(404, text="404 page not found"), "status 404"),
    "same_404_text": (DEVICE_NOT_FOUND, "status 404"),
    "unauthorized": (httpx.Response(401, json={"detail": BODY_TEXT}), "status 401"),
    "token_refused": (httpx.Response(403, json={"detail": BODY_TEXT}), "status 403"),
    "unprocessable": (httpx.Response(422, json={"detail": BODY_TEXT}), "status 422"),
    "server_error": (httpx.Response(500, text=BODY_TEXT), "status 500"),
    "unavailable": (httpx.Response(503, json={"detail": BODY_TEXT}), "status 503"),
    "no_content": (httpx.Response(204), "status 204"),
    "redirect": (httpx.Response(302, headers={"location": "/login"}), "status 302"),
    "connect_error": (httpx.ConnectError(BODY_TEXT), "ConnectError"),
    "timeout": (httpx.ReadTimeout(BODY_TEXT), "ReadTimeout"),
    "not_json": (httpx.Response(200, text=f"<html>{BODY_TEXT}</html>"), "not_json"),
    "empty_body": (httpx.Response(200, content=b""), "not_json"),
    "too_deep": (httpx.Response(200, text=TOO_DEEP), "too_deep"),
    "null": (httpx.Response(200, text="null"), "wrong_type"),
    "object": (httpx.Response(200, json={"items": []}), "wrong_type"),
    "item_not_object": (httpx.Response(200, json=[BODY_TEXT]), "wrong_field"),
    "item_without_id": (httpx.Response(200, json=[{"name": BODY_TEXT}]), "wrong_field"),
    "item_id_not_uuid": (httpx.Response(200, json=[{"id": BODY_TEXT}]), "wrong_field"),
    "another_device": (httpx.Response(200, json=[_entry(uuid.uuid4())]), "wrong_field"),
}


@pytest.mark.parametrize("registered", [True, False], ids=["registered", "left_the_registry"])
@pytest.mark.parametrize("case", UNCONFIRMED)
async def test_an_absence_inventory_does_not_confirm_keeps_the_row(
    inventory, caplog, case, registered
):
    """The single read's 404 alone, or a missing registry entry alone, removes nothing:
    a registered device is a failed poll and an unregistered one is deferred, as before
    issue #2134. The reason is a status, a fixed code, or a class name."""
    inventory.batch, reason = UNCONFIRMED[case]
    device_id = await _due_row(registered=registered)

    with caplog.at_level(logging.DEBUG):
        await run_tick(TestSessionLocal, client=None)

    row = await _row(device_id)
    assert row is not None
    expected = ("UNREACHABLE", 1) if registered else ("HEALTHY", 0)
    assert (row.last_status, row.consecutive_failures) == expected
    assert _as_utc(row.next_poll_at) > datetime.now(timezone.utc)
    assert (await _admin_list())["total"] == 2
    assert not _actions(caplog, "health_row_removed")
    (record,) = _actions(caplog, "device_absence_unknown")
    assert (record.levelno, record.reason) == (logging.WARNING, reason)
    assert BODY_TEXT not in caplog.text


async def test_a_404_for_a_device_inventory_lists_is_a_failed_poll(inventory, caplog):
    device_id = await _due_row(registered=True)
    inventory.existing.add(device_id)

    with caplog.at_level(logging.INFO):
        await run_tick(TestSessionLocal, client=None)

    row = await _row(device_id)
    assert (row.last_status, row.consecutive_failures) == ("UNREACHABLE", 1)
    assert not _actions(caplog, "device_absence_unknown")
    assert len(_actions(caplog, "health_poll_failed")) == 2


# What the single device read can answer besides 404. The batch read would say the
# device is absent, so a removal widened to any of these fails the test.
DEVICE_READ_FAILURES = {
    "unauthorized": httpx.Response(401, json={"detail": BODY_TEXT}),
    "token_refused": httpx.Response(403, json={"detail": BODY_TEXT}),
    "gone_410": httpx.Response(410, json={"detail": BODY_TEXT}),
    "unprocessable": httpx.Response(422, json={"detail": BODY_TEXT}),
    "server_error": httpx.Response(500, text=BODY_TEXT),
    "bad_gateway": httpx.Response(502, text=BODY_TEXT),
    "unavailable": httpx.Response(503, json={"detail": BODY_TEXT}),
    "connect_error": httpx.ConnectError(BODY_TEXT),
    "timeout": httpx.ReadTimeout(BODY_TEXT),
    "not_json": httpx.Response(200, text=BODY_TEXT),
    "too_deep": httpx.Response(200, text=TOO_DEEP),
    "list_body": httpx.Response(200, json=[]),
    "field_data_withheld": httpx.Response(200, json={"field_data_withheld": True}),
    "no_template_id": httpx.Response(200, json={"name": "sw1"}),
}


@pytest.mark.parametrize("case", DEVICE_READ_FAILURES)
async def test_a_device_read_that_fails_without_a_404_keeps_the_row(inventory, case):
    inventory.device = DEVICE_READ_FAILURES[case]
    device_id = await _due_row(registered=True)

    await run_tick(TestSessionLocal, client=None)

    row = await _row(device_id)
    assert (row.last_status, row.consecutive_failures) == ("UNREACHABLE", 1)
    assert inventory.batches == []


async def test_a_template_404_is_not_a_missing_device(inventory):
    """The device read answers; the template it names does not. That is a failed poll of
    an existing device, and inventory is not asked whether the device exists."""
    device_id = await _due_row(registered=True)
    inventory.device = httpx.Response(200, json={"template_id": str(uuid.uuid4()), "name": "sw1"})

    await run_tick(TestSessionLocal, client=None)

    row = await _row(device_id)
    assert (row.last_status, row.consecutive_failures) == ("UNREACHABLE", 1)
    assert inventory.batches == []


# --- The guard, and writers that meet the removal ---


@pytest.mark.parametrize("registered", [True, False], ids=["registered", "left_the_registry"])
async def test_a_row_rescheduled_after_the_claim_is_left_to_its_new_schedule(
    inventory, caplog, registered
):
    """While inventory answers, another writer moves the row's next poll. The removal
    belongs to the claim it was asked under, so it matches nothing; the next tick, under
    a claim of its own, removes the row."""
    device_id = await _due_row(registered=registered)
    rescheduled = datetime.now(timezone.utc) - timedelta(seconds=1)

    async def _reschedule_then_answer(_request):
        async with TestSessionLocal() as db:
            await db.execute(
                update(DeviceHealthStatus)
                .where(DeviceHealthStatus.device_id == device_id)
                .values(next_poll_at=rescheduled)
            )
            await db.commit()
        return httpx.Response(200, json=[])

    inventory.batch = _reschedule_then_answer
    with caplog.at_level(logging.INFO):
        await run_tick(TestSessionLocal, client=None)
    row = await _row(device_id)
    assert row is not None
    assert _as_utc(row.next_poll_at) == rescheduled
    assert (row.last_status, row.consecutive_failures) == ("HEALTHY", 0)
    assert not _actions(caplog, "health_row_removed")

    inventory.batch = None
    await run_tick(TestSessionLocal, client=None)
    assert await _row(device_id) is None


async def test_a_booking_event_after_the_removal_leaves_a_row_the_next_tick_removes(inventory):
    """`apply_tier_transition` inserts a row for a device with none, a deleted one too.
    That row is due at once, so the next tick removes it."""
    device_id = await _due_row(registered=False)
    await run_tick(TestSessionLocal, client=None)
    assert await _row(device_id) is None

    await apply_tier_transition(TestSessionLocal, [str(device_id)], TIER_IN_USE)
    row = await _row(device_id)
    assert (row.poll_tier, _as_utc(row.next_poll_at) <= datetime.now(timezone.utc)) == (
        TIER_IN_USE,
        True,
    )
    await run_tick(TestSessionLocal, client=None)
    assert await _row(device_id) is None


async def test_a_removal_that_fails_does_not_stop_the_tick(inventory, monkeypatch, caplog):
    """The removal under a poll's claim is inside the per-poll catch (OPS-POLL-14): the
    other due device is still polled, and the row comes due again after the window."""
    first, second = await _due_row(registered=True), await _due_row(registered=True)
    real = health_scheduler._remove_rows_of_absent_devices
    calls = []

    async def _first_call_fails(session_factory, device_ids, claimed_until):
        calls.append(list(device_ids))
        if len(calls) == 1:
            raise RuntimeError("database went away")
        await real(session_factory, device_ids, claimed_until)

    monkeypatch.setattr(health_scheduler, "_remove_rows_of_absent_devices", _first_call_fails)
    started = datetime.now(timezone.utc)
    await run_tick(TestSessionLocal, client=None)

    assert sorted(calls) == sorted([[first], [second]])
    kept, removed = calls[0][0], calls[1][0]
    assert await _row(removed) is None
    assert _as_utc((await _row(kept)).next_poll_at) >= started + CLAIM_WINDOW
    assert any("fire_poll crashed" in r.getMessage() for r in caplog.records)


async def test_a_poll_that_ends_after_its_row_was_removed_writes_nothing(
    inventory, monkeypatch, caplog
):
    """A poll that outlives its claim can end after a peer removed the row. It must not
    bring the deleted device back, nor stage an event about it."""
    device_id = uuid.uuid4()
    monkeypatch.setattr(
        health_scheduler, "fetch_device", AsyncMock(side_effect=RuntimeError("inventory down"))
    )
    monkeypatch.setattr(settings, "health_poll_max_consecutive_failures", 1)
    with caplog.at_level(logging.INFO):
        await fire_poll(TestSessionLocal, device_id, 60)
    assert await _row(device_id) is None
    assert await _count(OutboxEvent) == 0
    (record,) = _actions(caplog, "health_poll_row_gone")
    assert record_extras(record) == {
        "action": "health_poll_row_gone",
        "device_id": str(device_id),
    }


# --- The absence read alone ---


async def test_the_absence_read_without_a_token_calls_no_device_absent(
    inventory, monkeypatch, caplog
):
    monkeypatch.setattr(settings, "internal_api_token", "")
    assert await devices_absent_from_inventory([uuid.uuid4()]) == set()
    assert inventory.batches == []
    (record,) = _actions(caplog, "device_absence_unknown")
    assert record.reason == "RuntimeError"


async def test_the_absence_read_splits_at_inventorys_cap_and_one_failure_voids_all(
    inventory, monkeypatch
):
    monkeypatch.setattr(device_absence, "INVENTORY_BATCH_MAX_IDS", 2)
    ids = [uuid.uuid4() for _ in range(5)]
    inventory.existing.add(ids[3])
    # A repeated id is asked once.
    assert await devices_absent_from_inventory([*ids, ids[0]]) == set(ids) - {ids[3]}
    assert [len(batch) for batch in inventory.batches] == [2, 2, 1]

    async def _third_batch_fails(_request):
        return httpx.Response(503 if len(inventory.batches) == 3 else 200, json=[])

    inventory.batches.clear()
    inventory.batch = _third_batch_fails
    assert await devices_absent_from_inventory(ids) == set()
    assert len(inventory.batches) == 3


async def test_the_absence_read_of_no_ids_asks_nothing(inventory):
    assert await devices_absent_from_inventory([]) == set()
    assert inventory.batches == []


async def test_the_absence_read_is_bounded_in_total(inventory, monkeypatch, caplog):
    """The deadline covers the whole question, not each phase: an answer that never
    comes is a TimeoutError, so no device is absent."""
    monkeypatch.setattr(device_absence, "DEVICE_ABSENCE_DEADLINE_SECONDS", 0.05)

    async def _never(_request):
        await asyncio.Event().wait()

    inventory.batch = _never
    assert await devices_absent_from_inventory([uuid.uuid4()]) == set()
    (record,) = _actions(caplog, "device_absence_unknown")
    assert record.reason == "TimeoutError"
