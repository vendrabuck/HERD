"""A health row does not outlive its device (issue #2134, OPS-POLL-4, OPS-POLL-7,
OPS-POLL-8, OPS-POLL-14, OPS-POLL-15, OPS-POLL-16), and rows of devices outside the
registry take no poll's place, however many there are (issue #2189, OPS-POLL-4).

Each test runs the real tick (`run_tick`) with inventory answered at the HTTP level, so
every row of the answer table goes through the production reads: the single device read
(`GET /devices/{device_id}/internal`) and the batch read that says which devices exist
(`POST /internal/devices/batch`). Another device's row, not due, sits in the table
throughout and must come out as it went in.

The registry refresh period is set to a value other than `CLAIM_WINDOW`, which equals
the default period: a removal guarded on the wrong one of the two would pass every test
at the defaults and remove nothing on an installation with another period.
"""

import asyncio
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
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
from app.services.device_names import INVENTORY_BATCH_MAX_IDS
from app.services.health_scheduler import (
    CLAIM_WINDOW,
    TIER_IN_USE,
    apply_tier_transition,
    fire_poll,
    run_tick,
)
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.sql.dml import Delete, Update

from tests._driver_audit import record_extras

pytestmark = pytest.mark.asyncio

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)

_RealAsyncClient = httpx.AsyncClient

TOKEN = "health-row-token"
# Text of an upstream body that must reach no row, no answer, and no log line.
BODY_TEXT = "UPSTREAM-BODY-TEXT"
OTHER_DEVICE = uuid.uuid4()
# Polled before, not due in any test, and not further away than the device's interval
# (OPS-POLL-17).
OTHER_NEXT_POLL = datetime(2090, 1, 1, tzinfo=timezone.utc)
OTHER_LAST_POLL = datetime(2026, 1, 1, tzinfo=timezone.utc)
OTHER_INTERVAL = 2147483647
DEVICE_NOT_FOUND = httpx.Response(404, json={"detail": "Device not found"})
REFRESH = timedelta(seconds=120)
TICK = timedelta(seconds=30)
DAY_SECONDS = 86400
# The `inventory` fixture replaces it; the registry refresh tests put it back.
_real_refresh = health_scheduler._refresh_registry_if_due


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


class Inventory:
    """Inventory at the HTTP level. `device` and `batch` are each a response, an
    exception to raise, or a callable of the request; `batch` None answers truthfully
    from `existing`. `intervals` is the registry's answer (`GET /devices/health-config`),
    None for a registry read that fails."""

    def __init__(self):
        self.device = DEVICE_NOT_FOUND
        self.batch = None
        self.existing: set[uuid.UUID] = {OTHER_DEVICE}
        self.device_reads: list[str] = []
        self.batches: list[list[str]] = []
        self.intervals: dict[uuid.UUID, int] | None = {OTHER_DEVICE: OTHER_INTERVAL}

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["x-internal-token"] == TOKEN
        assert "authorization" not in request.headers
        if request.url.path == "/internal/devices/batch":
            assert request.method == "POST"
            asked = json.loads(request.content)["device_ids"]
            self.batches.append(asked)
            answer = self.batch
            if answer is None:
                intervals = self.intervals or {}
                return httpx.Response(
                    200,
                    json=[_entry(d, intervals.get(uuid.UUID(d))) for d in asked if self._has(d)],
                )
        elif request.url.path == "/devices/health-config":
            if self.intervals is None:
                return httpx.Response(503, json={"detail": BODY_TEXT})
            return httpx.Response(
                200,
                json=[
                    {"device_id": str(d), "resolved_interval_seconds": seconds}
                    for d, seconds in self.intervals.items()
                ],
            )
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


def _entry(device_id, interval: int | None = None) -> dict:
    return {
        "id": str(device_id),
        "name": "sw1",
        "connection_type": "Management Port Only",
        "status": "AVAILABLE",
        "resolved_poll_interval_seconds": interval,
    }


@pytest.fixture(autouse=True)
def refresh_period(monkeypatch):
    assert REFRESH != CLAIM_WINDOW
    monkeypatch.setattr(
        settings, "health_poll_registry_refresh_seconds", int(REFRESH.total_seconds())
    )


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
                last_polled_at=OTHER_LAST_POLL,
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
    health_scheduler._registry_last_refresh = None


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
    # The cached registry these tests fill was read: before that a tick takes no row
    # outside it.
    health_scheduler._registry_last_refresh = datetime.now(timezone.utc)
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
    assert before + REFRESH <= _as_utc(row.next_poll_at) <= datetime.now(timezone.utc) + REFRESH
    assert (row.last_status, row.consecutive_failures, row.last_polled_at) == ("HEALTHY", 0, None)


async def test_a_tick_polls_the_registered_row_beside_the_unregistered_ones(inventory):
    """One tick, a due row of each kind: the deferral and the removal are the
    unregistered rows' alone, and the registered device is still polled."""
    polled = await _due_row(registered=True)
    deferred, gone = [await _due_row(registered=False) for _ in range(2)]
    inventory.existing |= {polled, deferred}
    before = datetime.now(timezone.utc)

    stats = await run_tick(TestSessionLocal, client=None)

    assert stats == {
        "rows_due": 3,
        "rows_unregistered": 2,
        "rows_claimed": 1,
        "polls_fired": 1,
        "polls_deferred": 0,
    }
    assert inventory.device_reads == [f"/devices/{polled}/internal"]
    row = await _row(polled)
    assert (row.last_status, row.consecutive_failures) == ("UNREACHABLE", 1)
    assert _as_utc(row.last_polled_at) >= before
    row = await _row(deferred)
    assert (row.last_status, row.last_polled_at) == ("HEALTHY", None)
    assert _as_utc(row.next_poll_at) >= before + REFRESH
    assert await _row(gone) is None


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


class _FailingOnce:
    """A session factory whose first statement of type `kind` raises, as a database
    that refuses it would; every other statement runs."""

    def __init__(self, kind):
        self.failed = False

        class _Session(AsyncSession):
            async def execute(session, statement, *args, **kwargs):
                if isinstance(statement, kind) and not self.failed:
                    self.failed = True
                    raise RuntimeError(BODY_TEXT)
                return await super().execute(statement, *args, **kwargs)

        self._factory = async_sessionmaker(engine, expire_on_commit=False, class_=_Session)

    def __call__(self):
        return self._factory()


@pytest.mark.parametrize("registered", [True, False], ids=["registered", "left_the_registry"])
async def test_a_removal_that_fails_does_not_stop_the_tick(inventory, caplog, registered):
    """Both paths (OPS-POLL-14): the other deleted device's row still goes, the
    registered device is still polled, and the row whose removal failed comes due again
    at the time its claim gave it. The log line names the device and the exception
    class, never the exception's text."""
    gone = [await _due_row(registered=registered) for _ in range(2)]
    polled = await _due_row(registered=True)
    inventory.existing.add(polled)
    started = datetime.now(timezone.utc)

    factory = _FailingOnce(Delete)
    await run_tick(factory, client=None)

    assert factory.failed
    (kept,) = [d for d in gone if await _row(d) is not None]
    claim = CLAIM_WINDOW if registered else REFRESH
    kept_until = _as_utc((await _row(kept)).next_poll_at)
    assert started + claim <= kept_until <= datetime.now(timezone.utc) + claim
    assert (await _row(polled)).last_polled_at is not None
    (record,) = _actions(caplog, "health_row_removal_failed")
    assert record.levelno == logging.ERROR
    assert record_extras(record) == {
        "action": "health_row_removal_failed",
        "device_id": str(kept),
        "error_class": "RuntimeError",
    }
    assert BODY_TEXT not in caplog.text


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


# --- The registry refresh makes far-off rows outside the registry due (OPS-POLL-16) ---


class _Clock(datetime):
    """The scheduler's clock, moved by the test."""

    current: datetime

    @classmethod
    def now(cls, tz=None):
        return cls.current


@pytest.fixture
def clock(monkeypatch):
    _Clock.current = datetime(2026, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(health_scheduler, "datetime", _Clock)
    return _Clock


@pytest.fixture
def registry(inventory, clock, monkeypatch):
    """`inventory` with the real registry refresh, on the test's clock."""
    monkeypatch.setattr(health_scheduler, "_refresh_registry_if_due", _real_refresh)
    health_scheduler._registry_last_refresh = None
    return inventory


async def _tick(session_factory=TestSessionLocal) -> dict:
    async with httpx.AsyncClient() as client:
        return await run_tick(session_factory, client)


async def _row_at(next_poll_at: datetime, **values) -> uuid.UUID:
    device_id = uuid.uuid4()
    async with TestSessionLocal() as db:
        db.add(DeviceHealthStatus(device_id=device_id, next_poll_at=next_poll_at, **values))
        await db.commit()
    return device_id


async def test_a_refresh_takes_the_far_off_rows_outside_the_registry_and_no_other(registry, clock):
    """One refresh over a row of each kind, each a day ahead unless it says otherwise.
    A deleted device's row goes in the refresh's own tick. An existing device outside
    the registry (its interval was cleared) keeps its row, now one refresh ahead. A row
    outside the registry at most one refresh ahead, the exact instant included, keeps
    its schedule: such a device is asked about at every refresh already. A registered
    device's row that was polled before keeps its schedule too."""
    start = clock.current
    day = start + timedelta(days=1)
    gone = await _row_at(day)
    cleared = await _row_at(day, last_status="DEGRADED", consecutive_failures=2)
    near = await _row_at(start + REFRESH)
    registered = await _row_at(day, last_polled_at=start)
    registry.existing |= {cleared, near, registered}
    registry.intervals[registered] = DAY_SECONDS

    await _tick()

    (asked,) = registry.batches
    assert sorted(asked) == sorted([str(gone), str(cleared)])
    assert await _row(gone) is None
    row = await _row(cleared)
    assert _as_utc(row.next_poll_at) == start + REFRESH
    assert (row.last_status, row.consecutive_failures, row.last_polled_at) == ("DEGRADED", 2, None)
    assert _as_utc((await _row(near)).next_poll_at) == start + REFRESH
    assert _as_utc((await _row(registered)).next_poll_at) == day
    assert registry.device_reads == []


@pytest.mark.parametrize("refresh", ["failed", "not_due"])
async def test_without_a_successful_refresh_no_row_is_made_due(registry, clock, refresh):
    """A registry that could not be read says nothing about which devices left it, and
    between two refreshes the cached one is not judged again."""
    day = clock.current + timedelta(days=1)
    if refresh == "failed":
        registry.intervals = None
    else:
        await _tick()
        clock.current += REFRESH - timedelta(seconds=1)
    device_id = await _row_at(day)

    await _tick()

    assert _as_utc((await _row(device_id)).next_poll_at) == day
    assert registry.batches == []


async def test_a_registry_answer_with_no_usable_row_puts_off_no_due_row(registry, clock):
    """A 200 with rows of which none can be used is no registry (OPS-POLL-2): right after
    a start, a due row stays due and inventory is asked nothing about it. Over a registry
    that was read, a registered device is still polled, and a due row outside it takes
    its own share."""
    registry.device = httpx.Response(503)
    usable, registry.intervals = registry.intervals, {OTHER_DEVICE: True}
    waiting = await _row_at(clock.current)
    registry.existing.add(waiting)

    await _tick()

    assert _as_utc((await _row(waiting)).next_poll_at) == clock.current
    assert (registry.batches, registry.device_reads) == ([], [])

    polled = await _row_at(clock.current)
    registry.intervals = {**usable, polled: DAY_SECONDS}
    await _tick()
    clock.current += timedelta(seconds=DAY_SECONDS) + REFRESH
    registry.device_reads.clear()
    registry.batches.clear()
    registry.intervals = {OTHER_DEVICE: True}

    stats = await _tick()

    assert stats["polls_fired"] == 1
    assert registry.device_reads == [f"/devices/{polled}/internal"]
    assert registry.batches == [[str(waiting)]]
    assert _as_utc((await _row(waiting)).next_poll_at) == clock.current + REFRESH


async def test_a_failure_to_make_rows_due_stops_neither_the_refresh_nor_the_tick(
    registry, clock, caplog
):
    """The registry is the new one, a new device's row is seeded and polled in the same
    tick, one line names the exception class only, and the next refresh takes the row."""
    day = clock.current + timedelta(days=1)
    gone = await _row_at(day)
    added = uuid.uuid4()
    registry.intervals[added] = DAY_SECONDS
    registry.device = httpx.Response(503)

    factory = _FailingOnce(Update)
    stats = await _tick(factory)

    assert factory.failed
    assert stats["polls_fired"] == 1
    assert (await _row(added)).last_status == "UNREACHABLE"
    assert _as_utc((await _row(gone)).next_poll_at) == day
    (record,) = _actions(caplog, "health_rows_not_made_due")
    assert record.levelno == logging.ERROR
    assert record_extras(record) == {
        "action": "health_rows_not_made_due",
        "error_class": "RuntimeError",
    }
    assert BODY_TEXT not in caplog.text

    clock.current += REFRESH
    await _tick(factory)
    assert await _row(gone) is None


async def test_rows_past_one_chunk_are_made_due_too_and_a_tick_takes_its_share(
    registry, clock, monkeypatch
):
    """Five far-off rows in chunks of two: all due after one refresh, while the tick
    still asks about no more than `UNREGISTERED_ROWS_PER_TICK` of them."""
    monkeypatch.setattr(health_scheduler, "MAKE_DUE_CHUNK", 2)
    monkeypatch.setattr(health_scheduler, "UNREGISTERED_ROWS_PER_TICK", 3)
    for _ in range(5):
        await _row_at(clock.current + timedelta(days=1))

    assert (await _tick())["rows_due"] == 5
    assert [len(asked) for asked in registry.batches] == [3]
    clock.current += TICK
    assert (await _tick())["rows_due"] == 2
    assert await _count(DeviceHealthStatus) == 1


# What the scheduler knew of the device before it was deleted: its poll interval, None
# for one that never had any, and the failures its row had counted.
HISTORIES = {
    "polled_daily": (DAY_SECONDS, 0),
    "backing_off": (60, 20),
    "interval_cleared_before": (DAY_SECONDS, 0),
    "never_polled": (None, 0),
    "polled_every_refresh": (int(REFRESH.total_seconds()), 0),
}


@pytest.mark.parametrize("deleted_after", [1, 31, 89, 119], ids=lambda s: f"{s}s")
@pytest.mark.parametrize("history", HISTORIES)
async def test_a_row_outlives_its_device_by_at_most_two_refreshes_and_two_ticks(
    registry, clock, history, deleted_after
):
    """The bound of OPS-POLL-15 over the real schedule: the device's row is scheduled
    by a real tick, the device is deleted between two ticks, and ticks then run every
    TICK. In every history the row is gone within two refresh periods plus two ticks."""
    interval, failures = HISTORIES[history]
    device_id = await _row_at(clock.current, consecutive_failures=failures)
    registry.existing.add(device_id)
    registry.device = httpx.Response(503)
    if interval is not None:
        registry.intervals[device_id] = interval
    start = clock.current
    await _tick()
    scheduled = _as_utc((await _row(device_id)).next_poll_at) - start
    if history in ("polled_daily", "interval_cleared_before"):
        assert scheduled == timedelta(days=1)
    elif history == "backing_off":
        assert scheduled >= timedelta(seconds=settings.health_poll_backoff_cap_seconds)
    if history == "interval_cleared_before":
        # Cleared, and met by a refresh as an existing device, before the deletion.
        del registry.intervals[device_id]
        clock.current += REFRESH
        await _tick()
        assert await _row(device_id) is not None
        start = clock.current

    deleted_at = start + timedelta(seconds=deleted_after)
    registry.existing.discard(device_id)
    registry.intervals.pop(device_id, None)
    registry.device = DEVICE_NOT_FOUND
    clock.current = start + TICK * (deleted_after // TICK.seconds)
    while await _row(device_id) is not None:
        clock.current += TICK
        assert clock.current - deleted_at <= 2 * REFRESH + 2 * TICK, "the row outlived the bound"
        await _tick()


# --- Rows outside the registry take no poll's place (issue #2189, OPS-POLL-4) ---


async def _rows_at(times: list[datetime], **values) -> list[uuid.UUID]:
    ids = [uuid.uuid4() for _ in times]
    async with TestSessionLocal() as db:
        db.add_all(
            DeviceHealthStatus(device_id=d, next_poll_at=at, **values)
            for d, at in zip(ids, times, strict=True)
        )
        await db.commit()
    return ids


@pytest.fixture
def poll_starts(registry, monkeypatch):
    """Every device read, so every poll `fire_poll` starts, as (device, time) in order.
    The driver answers, so each poll reschedules its row one interval ahead."""
    starts: list[tuple[uuid.UUID, datetime]] = []

    async def _fetch_device(device_id):
        starts.append((device_id, _Clock.current))
        return {"template_id": str(uuid.uuid4()), "name": "sw1"}

    async def _run(*args, **kwargs):
        return SimpleNamespace(id=None, status="SUCCESS", output=None)

    monkeypatch.setattr(health_scheduler, "fetch_device", _fetch_device)
    monkeypatch.setattr(health_scheduler, "fetch_template", AsyncMock(return_value={}))
    monkeypatch.setattr(health_scheduler, "run_driver_action", _run)
    return starts


@pytest.mark.parametrize("kind", ["existing", "deleted"])
@pytest.mark.parametrize("outside", [0, 100, 500, 5000])
async def test_a_poll_starts_by_the_first_tick_after_it_is_due_beside_any_number_of_other_rows(
    registry, clock, poll_starts, outside, kind
):
    """Two batches of registered devices with an interval of two ticks, so every tick has
    exactly a full batch of polls due, beside `outside` rows the registry does not list:
    existing devices whose rows are due all along the refresh period, or devices that
    were all deleted at once, whose far-off rows the first refresh makes due together.
    Over three refreshes no poll starts more than one interval and one tick after the
    one before it. 5000 rows are more than the ticks of one refresh period take here."""
    start = clock.current
    batch = settings.health_poll_batch_size
    interval = 2 * TICK
    registered = await _rows_at(
        [start + TICK * (n // batch) for n in range(2 * batch)], last_polled_at=start - TICK
    )
    registry.intervals.update({d: int(interval.total_seconds()) for d in registered})
    if kind == "existing":
        others = await _rows_at([start + REFRESH * n / outside for n in range(outside)])
        registry.existing.update(others)
    else:
        others = await _rows_at([start + timedelta(days=1)] * outside)

    ticks = 3 * REFRESH // TICK
    per_tick = health_scheduler.UNREGISTERED_ROWS_PER_TICK
    for n in range(1, ticks + 1):
        fired = (await _tick())["polls_fired"]
        assert fired == batch
        if kind == "deleted":
            left = await _count(DeviceHealthStatus) - len(registered) - 1
            assert left == max(0, outside - n * per_tick)
        clock.current += TICK

    for n, device_id in enumerate(registered):
        first_due = start + TICK * (n // batch)
        times = [at for d, at in poll_starts if d == device_id]
        assert times == [first_due + interval * i for i in range(len(times))]
        assert len(times) == ticks // 2
    # At most one request a tick, of at most inventory's cap.
    assert len(registry.batches) <= ticks
    assert all(len(asked) <= INVENTORY_BATCH_MAX_IDS for asked in registry.batches)
    if kind == "existing":
        assert await _count(DeviceHealthStatus) == len(registered) + outside + 1


async def test_polls_past_the_batch_start_in_due_order_whatever_else_is_due(
    registry, clock, poll_starts, monkeypatch
):
    """The wait of a poll is what the registered rows due before it need: with r of them
    it starts in tick floor(r / batch) + 1. The rows outside the registry are due longer
    than all of them, and are seeded in the opposite order of the registered ones."""
    monkeypatch.setattr(settings, "health_poll_batch_size", 3)
    start = clock.current
    others = await _rows_at([start - timedelta(hours=1)] * 40)
    registry.existing.update(others)
    registered = await _rows_at([start - timedelta(seconds=n) for n in range(8)])
    registry.intervals.update(dict.fromkeys(registered, DAY_SECONDS))

    waiting = []
    for _ in range(4):
        stats = await _tick()
        waiting.append(stats["rows_due"] - stats["rows_unregistered"] - stats["polls_fired"])
        clock.current += TICK

    oldest_first = registered[::-1]
    assert [d for d, _ in poll_starts] == oldest_first
    assert [at for _, at in poll_starts] == [start + TICK * (r // 3) for r in range(8)]
    assert waiting == [5, 2, 0, 0]
    # Every row outside the registry was asked about in the first tick, and once.
    assert [sorted(asked) for asked in registry.batches] == [sorted(map(str, others))]


@pytest.mark.parametrize("outside", [3, 700])
async def test_an_existing_device_outside_the_registry_is_asked_about_once_a_refresh(
    registry, clock, outside
):
    """Over five refresh periods no device is asked about twice within one of them, its
    row is never removed, and none is left out."""
    others = await _rows_at([clock.current] * outside)
    registry.existing.update(others)
    asked_at: dict[str, list[datetime]] = {str(d): [] for d in others}
    for _ in range(5 * REFRESH // TICK):
        before = len(registry.batches)
        await _tick()
        for asked in registry.batches[before:]:
            for device_id in asked:
                asked_at[device_id].append(clock.current)
        clock.current += TICK
    for times in asked_at.values():
        assert len(times) == 5
        assert all(b - a >= REFRESH for a, b in zip(times, times[1:], strict=False))
    assert await _count(DeviceHealthStatus) == outside + 1


async def test_before_the_registry_is_read_once_a_tick_defers_no_row(registry, clock, poll_starts):
    """The service starts while inventory does not answer. The registry is empty, which
    says nothing about any device: a due row keeps its place and is not asked about, so
    the first tick that reads the registry polls it. A deleted device's row goes in that
    tick too."""
    start = clock.current
    (registered, gone) = await _rows_at([start, start])
    registry.intervals[registered] = DAY_SECONDS
    answer, registry.intervals = registry.intervals, None

    stats = await _tick()
    assert (stats["rows_due"], stats["polls_fired"]) == (2, 0)
    assert registry.batches == []
    assert [_as_utc((await _row(d)).next_poll_at) for d in (registered, gone)] == [start, start]

    registry.intervals = answer
    clock.current += TICK
    await _tick()
    assert poll_starts == [(registered, start + TICK)]
    assert await _row(gone) is None

    # A later read that fails keeps the registry it had, and the tick goes on as usual.
    registry.intervals = None
    clock.current += REFRESH
    (late,) = await _rows_at([clock.current])
    await _tick()
    assert await _row(late) is None


async def test_a_tick_asks_inventory_one_request_at_most():
    """What a tick takes outside the registry fits one request, and is not tied to the
    batch of polls."""
    assert health_scheduler.UNREGISTERED_ROWS_PER_TICK == INVENTORY_BATCH_MAX_IDS == 500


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
