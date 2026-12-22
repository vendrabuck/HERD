"""A committed config version is activity through HERD (issue #1945, CFG-VER-16).

The invariant: every config version that commits (a create or a restore) commits with
exactly one `device.activity` outbox row of kind `config_version` on
`herd.inventory.activity`, whose `occurred_at` is the version's `created_at`; a write
that is refused (403, 404, 409, 422, wherever it is refused) leaves no row. So the
outbox rows and the versions are in one-to-one correspondence, by device and instant,
whatever mix of writes ran. Every test here runs the real routes on a file-backed
SQLite with foreign keys enforced, so a device deleted under a write is refused by the
database itself, and checks the rows that are committed, read from a new session.
"""

from __future__ import annotations

import json
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest
from app.database import Base, get_db
from app.dependencies.auth import get_current_user_payload
from app.main import app
from app.models.device import Device, DeviceStatus
from app.models.device_config_version import DeviceConfigVersion
from app.models.driver_package import DriverPackage
from app.models.outbox import OutboxEvent
from app.models.template import DeviceTemplate
from app.routers import device_configs
from app.services.activity_events import (
    CONFIG_VERSION_ACTIVITY_SUBJECT,
    stage_config_version_activity,
)
from herd_common.activity import (
    ACTIVITY_EVENT_KEYS,
    ActivityKind,
    build_activity_event,
    parse_activity_event,
)
from herd_common.enums import TopologyType
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

UTC = timezone.utc
ADMIN = {"sub": "00000000-0000-0000-0000-000000000001", "username": "admin", "role": "admin"}
USER = {"sub": "00000000-0000-0000-0000-000000000002", "username": "viewer", "role": "user"}
OTHER_USER = "00000000-0000-0000-0000-000000000003"
_REAL_COMMIT = AsyncSession.commit


@pytest.fixture
async def sessions(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'inventory.db'}")

    @event.listens_for(engine.sync_engine, "connect")
    def _enforce_foreign_keys(dbapi_connection, _record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture(autouse=True)
def _no_upstreams():
    """No published schema (the registry judges), and no reservation blocks a restore,
    unless a test says otherwise."""
    with (
        patch(
            "app.routers.device_configs.published_schema_for_device",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "app.routers.device_configs.find_blocking_reservations_for_device",
            new=AsyncMock(return_value=[]),
        ),
    ):
        yield


@contextmanager
def _as(sessions, payload):
    async def db():
        async with sessions() as session:
            yield session

    app.dependency_overrides[get_db] = db
    app.dependency_overrides[get_current_user_payload] = lambda: payload
    try:
        yield AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    finally:
        app.dependency_overrides.clear()


async def _device(sessions) -> uuid.UUID:
    tag = uuid.uuid4().hex[:8]
    async with sessions() as s:
        driver = DriverPackage(
            name=f"drv-{tag}",
            connection_type="Management",
            filename="d.zip",
            storage_key=f"drivers/{tag}",
            size_bytes=1,
            sha256=tag,
            uploaded_by="admin",
        )
        s.add(driver)
        await s.flush()
        template = DeviceTemplate(
            name=f"tpl-{tag}",
            template_type="device",
            vendor="V",
            model="M",
            sections=[],
            driver_id=driver.id,
        )
        s.add(template)
        await s.flush()
        device = Device(
            name=f"dev-{tag}",
            template_id=template.id,
            topology_type=TopologyType.PHYSICAL,
            status=DeviceStatus.AVAILABLE,
            field_data={},
        )
        s.add(device)
        await s.commit()
        return device.id


async def _create(sessions, device_id, config=None, payload=ADMIN, description=None):
    body = {"config": config or {"vlan": 100}}
    if description is not None:
        body["description"] = description
    with _as(sessions, payload) as client:
        async with client:
            return await client.post(f"/devices/{device_id}/config-versions", json=body)


async def _restore(sessions, device_id, version_id, payload=ADMIN):
    with _as(sessions, payload) as client:
        async with client:
            return await client.post(
                f"/devices/{device_id}/config-versions/{version_id}/restore", json={}
            )


async def _events(sessions) -> list[OutboxEvent]:
    async with sessions() as s:
        return list((await s.execute(select(OutboxEvent))).scalars().all())


async def _versions(sessions) -> list[DeviceConfigVersion]:
    async with sessions() as s:
        return list((await s.execute(select(DeviceConfigVersion))).scalars().all())


def _instant(value: datetime) -> datetime:
    """SQLite hands a timezone-aware column back naive, in UTC."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


async def _assert_one_event_per_version(sessions) -> None:
    """The invariant: the outbox rows and the committed versions correspond one to one,
    by device and instant, and each row is the contract's payload of kind
    `config_version` on the inventory subject."""
    events = await _events(sessions)
    versions = await _versions(sessions)
    parsed = [parse_activity_event(e.payload) for e in events]
    assert [e.subject for e in events] == [CONFIG_VERSION_ACTIVITY_SUBJECT] * len(events)
    assert all(set(e.payload) == ACTIVITY_EVENT_KEYS | {"event_id"} for e in events)
    assert [(p.event_id, p.kind, p.reservation_id) for p in parsed] == [
        (e.id, ActivityKind.CONFIG_VERSION, None) for e in events
    ]
    assert sorted((p.device_id, p.occurred_at) for p in parsed) == sorted(
        (v.device_id, _instant(v.created_at)) for v in versions
    )


# --- each write that commits ----------------------------------------------------------


async def test_a_create_commits_with_exactly_one_event_at_the_versions_instant(sessions):
    device_id = await _device(sessions)
    resp = await _create(sessions, device_id)
    assert resp.status_code == 201
    (row,) = await _events(sessions)
    parsed = parse_activity_event(row.payload)
    (version,) = await _versions(sessions)
    assert row.subject == "herd.inventory.activity"
    assert (parsed.device_id, parsed.reservation_id, parsed.kind) == (
        device_id,
        None,
        ActivityKind.CONFIG_VERSION,
    )
    assert parsed.occurred_at == _instant(version.created_at)
    assert row.published_at is None


async def test_a_restore_commits_with_exactly_one_event_of_its_own(sessions):
    device_id = await _device(sessions)
    first = (await _create(sessions, device_id)).json()
    resp = await _restore(sessions, device_id, first["id"])
    assert resp.status_code == 201
    assert len(await _events(sessions)) == 2
    await _assert_one_event_per_version(sessions)


def _colliding_numbers(collisions: int):
    """`_next_version_number` answering 1 (already taken) `collisions` times, as a
    concurrent writer that won the race makes the read look, then the real max+1."""
    real = device_configs._next_version_number
    calls = {"n": 0}

    async def fake(db, device_id):
        calls["n"] += 1
        if calls["n"] <= collisions:
            return 1
        return await real(db, device_id)

    return fake, calls


@pytest.mark.parametrize("write", ["create", "restore"])
async def test_a_retried_allocation_commits_one_event_not_one_per_attempt(sessions, write):
    """Each attempt stages an event; the rollback after a collision discards it, so a
    version committed at the third attempt has one event, not three."""
    device_id = await _device(sessions)
    first = (await _create(sessions, device_id)).json()
    fake, calls = _colliding_numbers(2)
    with patch("app.routers.device_configs._next_version_number", new=fake):
        if write == "create":
            resp = await _create(sessions, device_id, {"vlan": 200})
        else:
            resp = await _restore(sessions, device_id, first["id"])
    assert (resp.status_code, resp.json()["version_number"], calls["n"]) == (201, 2, 3)
    assert len(await _events(sessions)) == 2
    await _assert_one_event_per_version(sessions)


def _staging_that_runs_a_statement():
    """`stage_config_version_activity` followed by a statement on the same session, as
    `enqueue_event` runs `pg_notify` on PostgreSQL. The statement autoflushes whatever
    the session holds at that moment, so a version already added there would be
    inserted by it, outside the allocation's `try`; here on SQLite, without Postgres."""

    async def stage(db, **kwargs):
        event_id = await stage_config_version_activity(db, **kwargs)
        await db.execute(select(1))
        return event_id

    return stage


@pytest.mark.parametrize("write", ["create", "restore"])
async def test_a_collision_is_retried_when_the_staging_runs_a_statement(sessions, write):
    """CFG-VER-16, the staging order: the event is staged BEFORE the version joins the
    session, so a staging statement's autoflush cannot insert a colliding version
    outside the retry. With the staging moved after `db.add`, the autoflush raises the
    unique violation from the staging and the write fails instead of being retried."""
    device_id = await _device(sessions)
    first = (await _create(sessions, device_id)).json()
    fake, calls = _colliding_numbers(1)
    with (
        patch("app.routers.device_configs._next_version_number", new=fake),
        patch(
            "app.routers.device_configs.stage_config_version_activity",
            new=_staging_that_runs_a_statement(),
        ),
    ):
        if write == "create":
            resp = await _create(sessions, device_id, {"vlan": 200})
        else:
            resp = await _restore(sessions, device_id, first["id"])
    assert (resp.status_code, resp.json()["version_number"], calls["n"]) == (201, 2, 2)
    assert len(await _events(sessions)) == 2
    await _assert_one_event_per_version(sessions)


# --- each refusal stages nothing ------------------------------------------------------


async def _refuse_422(sessions, device_id, version_id):
    return await _create(sessions, device_id, {"admin_password": "sneaky"})


async def _refuse_403_create(sessions, device_id, version_id):
    with patch(
        "app.routers.device_configs._user_can_manage_device", new=AsyncMock(return_value=False)
    ):
        return await _create(sessions, device_id, payload=USER)


async def _refuse_403_restore(sessions, device_id, version_id):
    with patch(
        "app.routers.device_configs._user_can_manage_device", new=AsyncMock(return_value=False)
    ):
        return await _restore(sessions, device_id, version_id, payload=USER)


async def _refuse_409_restore_guard(sessions, device_id, version_id):
    blocking = [{"id": str(uuid.uuid4()), "status": "ACTIVE", "user_id": OTHER_USER}]
    with patch(
        "app.routers.device_configs.find_blocking_reservations_for_device",
        new=AsyncMock(return_value=blocking),
    ):
        return await _restore(sessions, device_id, version_id)


async def _refuse_409_allocation(sessions, device_id, version_id):
    fake, _ = _colliding_numbers(10_000)
    with patch("app.routers.device_configs._next_version_number", new=fake):
        return await _create(sessions, device_id, {"vlan": 300})


async def _refuse_404_unknown_version(sessions, device_id, version_id):
    return await _restore(sessions, device_id, uuid.uuid4())


async def _refuse_404_unknown_device(sessions, device_id, version_id):
    return await _create(sessions, uuid.uuid4())


@contextmanager
def _before_the_first_commit(step):
    """The write awaits `step()` once, just before its first commit."""
    pending = [step]

    async def commit(self):
        if pending:
            await pending.pop()()
        await _REAL_COMMIT(self)

    with patch.object(AsyncSession, "commit", commit):
        yield pending


async def _delete_device(sessions, device_id):
    async with sessions() as s:
        await s.execute(delete(Device).where(Device.id == device_id))
        await s.commit()


async def _refuse_404_device_deleted_before_create_commits(sessions, device_id, version_id):
    with _before_the_first_commit(lambda: _delete_device(sessions, device_id)):
        return await _create(sessions, device_id, {"vlan": 400})


async def _refuse_404_device_deleted_before_restore_commits(sessions, device_id, version_id):
    with _before_the_first_commit(lambda: _delete_device(sessions, device_id)):
        return await _restore(sessions, device_id, version_id)


REFUSALS = {
    "422 validation": (_refuse_422, 422),
    "403 create without manage": (_refuse_403_create, 403),
    "403 restore without manage": (_refuse_403_restore, 403),
    "409 restore blocked by another user's reservation": (_refuse_409_restore_guard, 409),
    "409 allocation exhausted": (_refuse_409_allocation, 409),
    "404 unknown version": (_refuse_404_unknown_version, 404),
    "404 unknown device": (_refuse_404_unknown_device, 404),
    "404 device deleted before a create commits": (
        _refuse_404_device_deleted_before_create_commits,
        404,
    ),
    "404 device deleted before a restore commits": (
        _refuse_404_device_deleted_before_restore_commits,
        404,
    ),
}


@pytest.mark.parametrize("refusal", list(REFUSALS))
async def test_a_refused_write_stages_no_event(sessions, refusal):
    device_id = await _device(sessions)
    first = (await _create(sessions, device_id)).json()
    before = await _events(sessions)
    assert len(before) == 1
    refuse, status = REFUSALS[refusal]
    resp = await refuse(sessions, device_id, first["id"])
    assert resp.status_code == status
    assert [e.id for e in await _events(sessions)] == [e.id for e in before]
    if "deleted" in refusal:
        # The delete took the device's versions; the earlier version's event is a
        # committed fact and stays, and the refused write added none.
        assert await _versions(sessions) == []
    else:
        await _assert_one_event_per_version(sessions)


async def test_every_committed_version_has_one_event_after_any_mix_of_writes(sessions):
    """The invariant over a run of every kind of write on two devices: creates,
    restores, retried allocations, and each refusal, interleaved."""
    a, b = await _device(sessions), await _device(sessions)
    va = (await _create(sessions, a, {"vlan": 1})).json()
    vb = (await _create(sessions, b, {"vlan": 2})).json()
    for refuse, _ in REFUSALS.values():
        if "deleted" in refuse.__name__:
            continue
        await refuse(sessions, a, va["id"])
        await _restore(sessions, b, vb["id"])
        fake, _ = _colliding_numbers(1)
        with patch("app.routers.device_configs._next_version_number", new=fake):
            await _create(sessions, a, {"vlan": 3})
    assert len(await _versions(sessions)) == 2 + 2 * (len(REFUSALS) - 2)
    await _assert_one_event_per_version(sessions)


# --- what the payload holds -----------------------------------------------------------


async def test_the_payload_holds_no_configuration_text_description_or_author(sessions):
    """Only the contract's keys, and no value equal to (or holding) any text the writer
    submitted: the config's keys and values, the description, the author."""
    device_id = await _device(sessions)
    config = {"hostname": "cfg-host-7f3a", "ip": "10.9.8.7", "vlan": 4021}
    resp = await _create(sessions, device_id, config, description="desc-sentinel-91c2")
    assert resp.status_code == 201
    (row,) = await _events(sessions)
    (version,) = await _versions(sessions)
    assert set(row.payload) == ACTIVITY_EVENT_KEYS | {"event_id"}
    # Every value is the one the contract derives from the event, the device, and the
    # version's instant, so none holds the VLAN submitted. A substring check cannot say
    # that for a number: a random UUID, or the time's microseconds, holds "4021" by
    # chance (issue #2131).
    assert row.payload == {
        **build_activity_event(
            device_id=device_id,
            reservation_id=None,
            kind=ActivityKind.CONFIG_VERSION,
            occurred_at=_instant(version.created_at),
        ),
        "event_id": str(row.id),
    }
    # None of these can occur in a UUID or a time: each holds a letter past f, or three
    # dots where a time has at most one. So a substring check of them is exact.
    text = json.dumps(row.payload)
    for submitted in ["cfg-host-7f3a", "10.9.8.7", "hostname", "desc-sentinel-91c2"]:
        assert submitted not in text
    assert ADMIN["username"] not in row.payload.values()
    assert ADMIN["sub"] not in text


# --- the staging helper ---------------------------------------------------------------


async def test_the_helper_stages_in_the_callers_transaction_and_commits_nothing(sessions):
    device_id = await _device(sessions)
    at = datetime(2026, 6, 1, 10, 30, tzinfo=UTC)
    async with sessions() as s:
        event_id = await stage_config_version_activity(s, device_id=device_id, occurred_at=at)
        (staged,) = [o for o in s.new if isinstance(o, OutboxEvent)]
        assert staged.id == event_id
        await s.rollback()
    assert await _events(sessions) == []
    parsed = parse_activity_event(staged.payload)
    assert (parsed.device_id, parsed.occurred_at) == (device_id, at)


async def test_the_helper_refuses_a_time_without_an_offset(sessions):
    async with sessions() as s:
        with pytest.raises(ValueError):
            await stage_config_version_activity(
                s, device_id=uuid.uuid4(), occurred_at=datetime(2026, 6, 1, 10, 30)
            )
