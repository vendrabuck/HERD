"""A counted run stages exactly one `device.activity` event in its own transaction
(issue #1944, CFG-RUN-11).

- The classification, enumerated: the initiator values are read from the CHECK
  constraint of `execution_runs` (the model's, the one `create_all` builds), and each
  must be classified in `EXPECTED` below, written out here, and in the emitter's
  `INITIATOR_KINDS`. A value added to the constraint fails until both name it counted
  or not counted.
- For every value a writer may name, `create_execution_run` stages one outbox row on
  `herd.execution.activity` when counted and none when not; the payload's key set is
  the contract's plus `event_id`; its `occurred_at` is the stored `created_at`; its
  `reservation_id` is the run's, null when the run has none; a configure run's
  configuration, the run's user, and its retrying admin are nowhere in it.
- The same transaction: a commit that fails at the flush holding the event leaves
  neither the run nor the event.
- Through the real routes: an execute with a login token, one with an API token, the
  internal execute, and a retry each stage exactly one event of their kind; the device
  check stages none. The health poll (`test_health_poll_audit.py`, which counts every
  outbox row a poll stages), the recipe step (`test_recipe_step_audit.py`), and the
  wiring writers stage none because their calls name the initiators classified here as
  not counted, which `test_run_initiator.py`'s scan pins call by call.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import jwt
import pytest
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.execution_run import ExecutionRun, RunInitiator
from app.models.outbox import OutboxEvent
from app.routers import executions as ex_router
from app.services import execution_service as ex_service
from app.services.activity_events import INITIATOR_KINDS, activity_kind
from app.services.execution_service import create_execution_run
from herd_common.activity import (
    ACTIVITY_EVENT_KEYS,
    ACTIVITY_SUBJECT,
    parse_activity_event,
)
from herd_common.timeutil import to_utc_instant
from httpx import ASGITransport, AsyncClient
from sqlalchemy import CheckConstraint, event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)

# Every initiator and the kind its run is counted as (None: not counted), written out.
EXPECTED = {
    "user": "run_user",
    "api_token": "run_api_token",
    "scheduled_apply": "run_scheduled_apply",
    "retry": "run_retry",
    "health_poll": None,
    "device_check": None,
    "wiring": None,
    "dynamic_instance": None,
    "unknown": None,
}
WRITABLE = [value for value in EXPECTED if value != "unknown"]
# Text that must never reach an event payload.
MARKER = "conf-marker-5c1d"


def _constraint_values() -> list[str]:
    """The initiator values the model's CHECK constraint admits, in its order."""
    (check,) = [
        c
        for c in ExecutionRun.__table__.constraints
        if isinstance(c, CheckConstraint) and c.name == "ck_execution_runs_initiator"
    ]
    text = str(check.sqltext)
    assert text.startswith("initiator IN ("), text
    return re.findall(r"'([^']*)'", text)


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


async def _events() -> list[OutboxEvent]:
    async with TestSessionLocal() as session:
        return list((await session.execute(select(OutboxEvent))).scalars().all())


async def _runs() -> list[ExecutionRun]:
    async with TestSessionLocal() as session:
        return list((await session.execute(select(ExecutionRun))).scalars().all())


def _write_kwargs(**overrides) -> dict:
    return {
        "device_id": uuid.uuid4(),
        "driver_id": uuid.uuid4(),
        "driver_sha256": "sha",
        "action": "status",
        "user_id": uuid.uuid4(),
        "input_params": {},
        **overrides,
    }


def test_every_initiator_of_the_constraint_is_classified():
    values = _constraint_values()
    assert len(values) == len(set(values)) > 0
    assert set(values) == set(EXPECTED), "classify the new initiator in EXPECTED"
    assert {k.value: (v.value if v else None) for k, v in INITIATOR_KINDS.items()} == EXPECTED
    for value in values:
        kind = activity_kind(RunInitiator(value))
        assert (kind.value if kind else None) == EXPECTED[value]


def test_an_initiator_the_table_does_not_classify_writes_nothing(monkeypatch):
    """`activity_kind` raises for an initiator missing from the table, rather than
    treating it as not counted."""
    monkeypatch.delitem(INITIATOR_KINDS, RunInitiator.WIRING)
    with pytest.raises(KeyError):
        activity_kind(RunInitiator.WIRING)


async def test_an_unclassified_initiator_leaves_no_run_pending_in_the_session(monkeypatch):
    """`create_execution_run` classifies the initiator before it adds the row, so the
    KeyError leaves the caller's session without a pending run: a later commit of that
    session writes no run without its event."""
    monkeypatch.delitem(INITIATOR_KINDS, RunInitiator.WIRING)
    async with TestSessionLocal() as session:
        with pytest.raises(KeyError):
            await create_execution_run(session, **_write_kwargs(), initiator="wiring")
        assert [obj for obj in session.new if isinstance(obj, ExecutionRun)] == []
        await session.commit()
    assert await _runs() == []
    assert await _events() == []


@pytest.mark.parametrize("value", WRITABLE)
@pytest.mark.parametrize("with_reservation", [True, False], ids=["reservation", "none"])
async def test_a_run_stages_one_event_exactly_when_its_initiator_is_counted(
    value, with_reservation
):
    reservation_id = uuid.uuid4() if with_reservation else None
    admin = uuid.uuid4() if value == "retry" else None
    async with TestSessionLocal() as session:
        run = await create_execution_run(
            session,
            **_write_kwargs(reservation_id=reservation_id),
            initiator=value,
            retried_by=admin,
        )
    events = await _events()
    if EXPECTED[value] is None:
        assert events == []
        return
    (row,) = events
    assert row.subject == ACTIVITY_SUBJECT == "herd.execution.activity"
    assert set(row.payload) == ACTIVITY_EVENT_KEYS | {"event_id"}
    parsed = parse_activity_event(row.payload)
    assert parsed.event_id == row.id
    assert (parsed.device_id, parsed.reservation_id, parsed.kind.value) == (
        run.device_id,
        reservation_id,
        EXPECTED[value],
    )
    (stored,) = await _runs()
    assert parsed.occurred_at == to_utc_instant(stored.created_at)
    text = json.dumps(row.payload)
    assert str(run.user_id) not in text
    if admin is not None:
        assert str(admin) not in text


async def test_unknown_writes_no_run_and_no_event():
    async with TestSessionLocal() as session:
        with pytest.raises(ValueError):
            await create_execution_run(session, **_write_kwargs(), initiator="unknown")
    assert await _events() == []
    assert await _runs() == []


async def test_a_configure_run_puts_none_of_its_configuration_in_the_event():
    async with TestSessionLocal() as session:
        await create_execution_run(
            session,
            **_write_kwargs(action="configure"),
            method_kwargs={"config": {"hostname": MARKER, "enable_secret": MARKER}},
            config_version_id=uuid.uuid4(),
            initiator=RunInitiator.USER,
        )
    (row,) = await _events()
    assert MARKER not in json.dumps(row.payload)
    assert set(row.payload) == ACTIVITY_EVENT_KEYS | {"event_id"}


async def test_occurred_at_is_the_one_clock_read_of_created_at(monkeypatch):
    """The row's created_at and the payload's occurred_at are the same instant, the
    one read the function made, never the database's own clock."""
    instant = datetime(2026, 3, 4, 5, 6, 7, 891011, tzinfo=timezone.utc)

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant

    monkeypatch.setattr(ex_service, "datetime", _Clock)
    async with TestSessionLocal() as session:
        await create_execution_run(session, **_write_kwargs(), initiator=RunInitiator.USER)
    (row,) = await _events()
    (stored,) = await _runs()
    assert row.payload["occurred_at"] == "2026-03-04T05:06:07.891011+00:00"
    assert to_utc_instant(stored.created_at) == instant


class _FlushRefused(Exception):
    """Raised by the test's flush hook in place of a database error."""


@pytest.mark.parametrize("value", [v for v in WRITABLE if EXPECTED[v] is not None])
async def test_a_failed_commit_leaves_neither_the_run_nor_its_event(value):
    """The event is staged in the run row's transaction: a commit that fails at the
    flush that writes the event leaves no outbox row and no run row. Staged after a
    separate commit of the run, the run would remain without its event."""

    def refuse_the_event_flush(session, flush_context, instances):
        if any(isinstance(obj, OutboxEvent) for obj in session.new):
            raise _FlushRefused()

    async with TestSessionLocal() as session:
        event.listen(session.sync_session, "before_flush", refuse_the_event_flush)
        with pytest.raises(_FlushRefused):
            await create_execution_run(
                session,
                **_write_kwargs(),
                initiator=value,
                retried_by=uuid.uuid4() if value == "retry" else None,
            )
        await session.rollback()
    assert await _events() == []
    assert await _runs() == []


# --- The routes, through the real app and a real JWT --------------------------------

DEVICE_ID = uuid.uuid4()
TEMPLATE_ID = uuid.uuid4()
BODY_USER = uuid.uuid4()
CALLER = uuid.uuid4()
INTERNAL_TOKEN = "activity-test-internal-token"
EXECUTE_BODY = {"device_id": str(DEVICE_ID), "user_id": str(BODY_USER), "action": "status"}


def _bearer(**claims) -> dict:
    token = jwt.encode(
        {"sub": str(CALLER), "username": "caller", "role": "admin", **claims},
        settings.secret_key,
        algorithm=settings.algorithm,
    )
    return {"Authorization": f"Bearer {token}"}


async def _override_get_db():
    async with TestSessionLocal() as session:
        yield session


@pytest.fixture
async def client(monkeypatch):
    app.dependency_overrides[get_db] = _override_get_db
    monkeypatch.setattr(settings, "internal_api_token", INTERNAL_TOKEN)
    device = {
        "id": str(DEVICE_ID),
        "driver_id": str(uuid.uuid4()),
        "driver_sha256": "sha",
        "driver_filename": "driver.zip",
        "connection_type": "Management",
        "template_id": str(TEMPLATE_ID),
        "field_data": {},
        "name": "dev",
    }
    monkeypatch.setattr(ex_router, "fetch_device", AsyncMock(return_value=device))
    monkeypatch.setattr(
        ex_router, "fetch_template", AsyncMock(return_value={"id": str(TEMPLATE_ID)})
    )
    monkeypatch.setattr(ex_service, "load_driver", AsyncMock(return_value="/tmp/driver"))
    monkeypatch.setattr(ex_service, "get_driver_metadata", AsyncMock(return_value={}))
    monkeypatch.setattr(ex_service, "get_driver_config_schema", AsyncMock(return_value=None))
    monkeypatch.setattr(ex_service, "validate_device_config", lambda *a, **k: None)
    monkeypatch.setattr(ex_service, "validate_device_config_with_schema", lambda *a, **k: None)
    sandbox = MagicMock(return_value={"success": True, "output": "ok", "duration_ms": 1})
    monkeypatch.setattr(ex_service, "execute_driver_method", sandbox)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


def _kinds(events: list[OutboxEvent]) -> list[str]:
    assert all(e.subject == ACTIVITY_SUBJECT for e in events)
    return [parse_activity_event(e.payload).kind.value for e in events]


@pytest.mark.parametrize(
    ("claims", "kind"),
    [({}, "run_user"), ({"auth_source": "api_token"}, "run_api_token")],
    ids=["session", "api-token"],
)
async def test_an_execute_stages_one_event(client, claims, kind):
    resp = await client.post("/execute", json=EXECUTE_BODY, headers=_bearer(**claims))
    assert resp.status_code == 201, resp.text
    events = await _events()
    assert _kinds(events) == [kind]
    assert parse_activity_event(events[0].payload).device_id == DEVICE_ID


async def test_an_internal_execute_stages_one_scheduled_apply_event(client):
    resp = await client.post(
        "/execute/internal",
        json={**EXECUTE_BODY, "action": "configure", "method_kwargs": {"hostname": MARKER}},
        headers={"X-Internal-Token": INTERNAL_TOKEN},
    )
    assert resp.status_code == 201, resp.text
    events = await _events()
    assert _kinds(events) == ["run_scheduled_apply"]
    assert MARKER not in json.dumps(events[0].payload)


@pytest.mark.parametrize("original_initiator", WRITABLE)
async def test_a_retry_stages_one_retry_event_for_its_reservation(client, original_initiator):
    """A retry counts as `run_retry` whatever the retried run's own initiator was: a
    retried health-poll or wiring run counts, though the run it retries did not."""
    reservation_id = uuid.uuid4()
    async with TestSessionLocal() as session:
        original = await create_execution_run(
            session,
            **_write_kwargs(device_id=DEVICE_ID, reservation_id=reservation_id),
            initiator=original_initiator,
            retried_by=uuid.uuid4() if original_initiator == "retry" else None,
        )
        await ex_service.update_execution_run(session, original, "FAILED", error="boom")
    staged = await _events()
    assert _kinds(staged) == (
        [EXPECTED[original_initiator]] if EXPECTED[original_initiator] else []
    )
    resp = await client.post(f"/runs/{original.id}/retry", headers=_bearer())
    assert resp.status_code == 200, resp.text
    events = [e for e in await _events() if e.id not in {s.id for s in staged}]
    assert _kinds(events) == ["run_retry"]
    assert parse_activity_event(events[0].payload).reservation_id == reservation_id


async def test_a_device_check_stages_no_event(client):
    resp = await client.post(
        "/device-check",
        json={"device_id": str(DEVICE_ID), "user_id": str(BODY_USER)},
        headers={"X-Internal-Token": INTERNAL_TOKEN},
    )
    assert resp.status_code == 200, resp.text
    assert len(await _runs()) == 3
    assert await _events() == []
