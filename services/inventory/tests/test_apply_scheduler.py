"""Unit tests for app.services.apply_scheduler.fire_job + _due_jobs.

The full polling loop is integration-shaped; these tests exercise the
deterministic per-job pipeline against an in-memory DB and a fake httpx
client so we can assert the state transitions without timing.
"""

import asyncio
import contextlib
import logging
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from app.database import Base
from app.models.device import Device, DeviceStatus
from app.models.device_config_apply_job import DeviceConfigApplyJob
from app.models.device_config_version import DeviceConfigVersion
from app.models.driver_package import DriverPackage
from app.models.template import DeviceTemplate
from app.services import apply_scheduler
from app.services.apply_outcome import STORED_CONFIG_TOO_DEEP_DETAIL
from app.services.apply_scheduler import (
    CREATOR_UNAUTHORIZED_ERROR,
    DRIVER_CANNOT_CONFIGURE_ERROR,
    _due_jobs,
    _mark_failed_in_fresh_session,
    _post_internal_execute,
    _reservation_active,
    _ReservationNotKnown,
    _resweep_stale_running,
    fire_job,
    stale_running_after,
)
from herd_common.enums import TopologyType
from herd_common.json_depth import JSON_OBJECT_MAX_DEPTH
from sqlalchemy import update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)


def _patch_creator_authorized(monkeypatch, allowed: bool = True):
    """Stub the issue #704 fire-time authority re-check.

    Every fire_job test that exercises the pipeline PAST the reservation
    branch needs this: the real check calls out to acl/reservations over
    HTTP, which is not reachable from a unit test. Tests that specifically
    exercise the re-check's own skip/closed-failure behavior patch it
    differently (or not at all, to prove the real function fails closed).
    """

    async def _fake(job):
        return allowed

    monkeypatch.setattr(apply_scheduler, "_creator_still_authorized", _fake)


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


class FakeResponse:
    def __init__(self, status_code: int, body: dict | None = None):
        self.status_code = status_code
        self._body = body or {}
        self.text = ""

    def json(self, **_kwargs):
        return self._body


class FakeClient:
    """Async httpx.AsyncClient stand-in driven by a route table."""

    def __init__(
        self,
        post_responses: dict[str, FakeResponse] | None = None,
        get_responses: dict[str, FakeResponse] | None = None,
    ):
        self._post = post_responses or {}
        self._get = get_responses or {}
        self.posts: list[tuple[str, dict, dict]] = []
        self.gets: list[tuple[str, dict]] = []

    async def post(self, url, json=None, headers=None, timeout=None):
        self.posts.append((url, json, headers or {}))
        for key, resp in self._post.items():
            if key in url:
                return resp
        return FakeResponse(500, {"detail": "no route"})

    async def get(self, url, headers=None, timeout=None):
        self.gets.append((url, headers or {}))
        for key, resp in self._get.items():
            if key in url:
                return resp
        return FakeResponse(404, {})


async def _seed_version_and_job(
    db,
    *,
    scheduled_for: datetime,
    reservation_id: uuid.UUID | None = None,
) -> tuple[DeviceConfigVersion, DeviceConfigApplyJob]:
    device_id = uuid.uuid4()
    version = DeviceConfigVersion(
        device_id=device_id,
        version_number=1,
        connection_type="Management",
        config={"vlan": 100},
        created_by=uuid.uuid4(),
        author_name="alice",
    )
    db.add(version)
    await db.flush()
    job = DeviceConfigApplyJob(
        device_id=device_id,
        version_id=version.id,
        scheduled_for=scheduled_for,
        reservation_id=reservation_id,
        status="pending",
        created_by=uuid.uuid4(),
        author_name="alice",
    )
    db.add(job)
    await db.commit()
    return version, job


_driver_counter = 0


async def _seed_device_version_and_job(
    db,
    *,
    connection_type: str,
    scheduled_for: datetime,
) -> tuple[Device, DeviceConfigVersion, DeviceConfigApplyJob]:
    """Like _seed_version_and_job, but with a REAL Device/Template/Driver row
    (issue #839/#840 fire-time gate needs the device's current driver, not
    the version's frozen connection_type)."""
    global _driver_counter
    _driver_counter += 1
    driver = DriverPackage(
        name=f"SchedDrv{_driver_counter}",
        connection_type=connection_type,
        filename="d.zip",
        storage_key=f"drivers/sched-{_driver_counter}",
        size_bytes=10,
        sha256=f"sha-{_driver_counter}",
        uploaded_by="admin",
    )
    db.add(driver)
    await db.flush()
    template = DeviceTemplate(
        name=f"SchedTpl{_driver_counter}",
        driver_id=driver.id,
        sections=[],
    )
    db.add(template)
    await db.flush()
    device = Device(
        name=f"sched-dev-{_driver_counter}",
        template_id=template.id,
        topology_type=TopologyType.PHYSICAL,
        status=DeviceStatus.AVAILABLE,
        field_data={},
    )
    db.add(device)
    await db.flush()
    version = DeviceConfigVersion(
        device_id=device.id,
        version_number=1,
        connection_type=connection_type,
        config={"vlan": 100} if connection_type == "Management" else {"routes": []},
        created_by=uuid.uuid4(),
        author_name="alice",
    )
    db.add(version)
    await db.flush()
    job = DeviceConfigApplyJob(
        device_id=device.id,
        version_id=version.id,
        scheduled_for=scheduled_for,
        status="pending",
        created_by=uuid.uuid4(),
        author_name="alice",
    )
    db.add(job)
    await db.commit()
    return device, version, job


@pytest.mark.asyncio
async def test_due_jobs_returns_only_pending_and_due():
    async with TestSessionLocal() as db:
        now = datetime.now(timezone.utc)
        # Pending due
        await _seed_version_and_job(db, scheduled_for=now - timedelta(seconds=10))
        # Pending future
        await _seed_version_and_job(db, scheduled_for=now + timedelta(minutes=5))

        due = await _due_jobs(db, now)
        assert len(due) == 1
        # SQLite returns naïve timestamps; compare on the unix epoch instead.
        assert due[0].scheduled_for.replace(tzinfo=timezone.utc) < now


@pytest.mark.asyncio
async def test_fire_job_success(monkeypatch):
    async with TestSessionLocal() as db:
        now = datetime.now(timezone.utc)
        _, job = await _seed_version_and_job(db, scheduled_for=now)

        monkeypatch.setattr(
            "app.services.apply_scheduler.settings.internal_api_token", "token", raising=False
        )
        _patch_creator_authorized(monkeypatch)
        run_id = "11111111-1111-1111-1111-111111111111"
        client = FakeClient(
            post_responses={
                "/execute/internal": FakeResponse(201, {"id": run_id, "status": "SUCCESS"}),
            }
        )
        await fire_job(db, job, client)
        await db.refresh(job)
        assert job.status == "success"
        assert str(job.run_id) == run_id
        assert job.fired_at is not None


@pytest.mark.asyncio
async def test_fire_job_failed_when_execution_returns_500(monkeypatch):
    async with TestSessionLocal() as db:
        now = datetime.now(timezone.utc)
        _, job = await _seed_version_and_job(db, scheduled_for=now)

        monkeypatch.setattr(
            "app.services.apply_scheduler.settings.internal_api_token", "token", raising=False
        )
        _patch_creator_authorized(monkeypatch)
        client = FakeClient(
            post_responses={
                "/execute/internal": FakeResponse(500, {"detail": "boom"}),
            }
        )
        await fire_job(db, job, client)
        await db.refresh(job)
        assert job.status == "failed"
        assert "500" in (job.error or "")


@pytest.mark.asyncio
async def test_fire_job_skipped_when_reservation_not_active(monkeypatch):
    async with TestSessionLocal() as db:
        now = datetime.now(timezone.utc)
        reservation_id = uuid.uuid4()
        _, job = await _seed_version_and_job(db, scheduled_for=now, reservation_id=reservation_id)

        monkeypatch.setattr(
            "app.services.apply_scheduler.settings.internal_api_token", "token", raising=False
        )
        client = FakeClient(
            get_responses={
                str(reservation_id): FakeResponse(
                    200, {"id": str(reservation_id), "status": "COMPLETED", "is_active": False}
                )
            },
        )
        await fire_job(db, job, client)
        await db.refresh(job)
        assert job.status == "skipped"
        assert "reservation" in (job.error or "")


@pytest.mark.asyncio
async def test_fire_job_proceeds_when_reservation_active(monkeypatch):
    async with TestSessionLocal() as db:
        now = datetime.now(timezone.utc)
        reservation_id = uuid.uuid4()
        _, job = await _seed_version_and_job(db, scheduled_for=now, reservation_id=reservation_id)

        monkeypatch.setattr(
            "app.services.apply_scheduler.settings.internal_api_token", "token", raising=False
        )
        _patch_creator_authorized(monkeypatch)
        client = FakeClient(
            get_responses={
                str(reservation_id): FakeResponse(
                    200, {"id": str(reservation_id), "status": "ACTIVE", "is_active": True}
                )
            },
            post_responses={
                "/execute/internal": FakeResponse(
                    201,
                    {"id": "22222222-2222-2222-2222-222222222222", "status": "SUCCESS"},
                ),
            },
        )
        await fire_job(db, job, client)
        await db.refresh(job)
        assert job.status == "success"


# --- Fire-time creator authority re-check (issue #704) ----------------------


@pytest.mark.asyncio
async def test_fire_job_skips_when_creator_no_longer_authorized(monkeypatch):
    """Spec #704 test (1): null reservation_id, creator no longer qualifies
    -> skipped with the pinned error and no execution call attempted."""
    async with TestSessionLocal() as db:
        now = datetime.now(timezone.utc)
        _, job = await _seed_version_and_job(db, scheduled_for=now)

        monkeypatch.setattr(
            "app.services.apply_scheduler.settings.internal_api_token", "token", raising=False
        )
        _patch_creator_authorized(monkeypatch, allowed=False)
        client = FakeClient(
            post_responses={
                "/execute/internal": FakeResponse(201, {"id": "x", "status": "SUCCESS"}),
            }
        )
        await fire_job(db, job, client)
        await db.refresh(job)
        assert job.status == "skipped"
        assert job.error == CREATOR_UNAUTHORIZED_ERROR
        assert client.posts == []


@pytest.mark.asyncio
async def test_fire_job_skips_when_reservation_active_but_creator_unauthorized(monkeypatch):
    """Spec #704 test (2): the reservation_id branch passing (reservation is
    active) does not substitute for the creator's own standing; the job
    still skips on the pinned authority error, not the reservation error."""
    async with TestSessionLocal() as db:
        now = datetime.now(timezone.utc)
        reservation_id = uuid.uuid4()
        _, job = await _seed_version_and_job(db, scheduled_for=now, reservation_id=reservation_id)

        monkeypatch.setattr(
            "app.services.apply_scheduler.settings.internal_api_token", "token", raising=False
        )
        _patch_creator_authorized(monkeypatch, allowed=False)
        client = FakeClient(
            get_responses={
                str(reservation_id): FakeResponse(
                    200, {"id": str(reservation_id), "status": "ACTIVE", "is_active": True}
                )
            },
            post_responses={
                "/execute/internal": FakeResponse(201, {"id": "x", "status": "SUCCESS"}),
            },
        )
        await fire_job(db, job, client)
        await db.refresh(job)
        assert job.status == "skipped"
        assert job.error == CREATOR_UNAUTHORIZED_ERROR
        assert client.posts == []


@pytest.mark.asyncio
async def test_fire_job_positive_control_authorized_creator_fires(monkeypatch):
    """Spec #704 test (3): positive control, an authorized creator's job
    still fires and resolves success once the new gate is satisfied."""
    async with TestSessionLocal() as db:
        now = datetime.now(timezone.utc)
        _, job = await _seed_version_and_job(db, scheduled_for=now)

        monkeypatch.setattr(
            "app.services.apply_scheduler.settings.internal_api_token", "token", raising=False
        )
        _patch_creator_authorized(monkeypatch, allowed=True)
        run_id = "44444444-4444-4444-4444-444444444444"
        client = FakeClient(
            post_responses={
                "/execute/internal": FakeResponse(201, {"id": run_id, "status": "SUCCESS"}),
            }
        )
        await fire_job(db, job, client)
        await db.refresh(job)
        assert job.status == "success"
        assert str(job.run_id) == run_id


@pytest.mark.asyncio
async def test_fire_job_puts_the_job_back_when_the_authority_check_is_unreachable(monkeypatch):
    """Issue #2254: with acl and reservations unreachable the job is not fired and
    not ended either; it is back in the queue with no outcome. Exercised end to end
    through the real herd_common helper rather than a stubbed
    _creator_still_authorized, by making the underlying httpx.AsyncClient raise a
    connection error for every call the helper makes.
    """

    class _RaisingAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def request(self, method, url, **kwargs):
            raise httpx.ConnectError("acl/auth unreachable")

    async with TestSessionLocal() as db:
        now = datetime.now(timezone.utc)
        _, job = await _seed_version_and_job(db, scheduled_for=now)

        monkeypatch.setattr(
            "app.services.apply_scheduler.settings.internal_api_token", "token", raising=False
        )
        monkeypatch.setattr("herd_common.internal_client.httpx.AsyncClient", _RaisingAsyncClient)
        client = FakeClient(
            post_responses={
                "/execute/internal": FakeResponse(201, {"id": "x", "status": "SUCCESS"}),
            }
        )
        await fire_job(db, job, client)
        await db.refresh(job)
        assert (job.status, job.error, job.fired_at) == ("pending", None, None)
        assert job.claimed_at is None
        assert client.posts == []


@pytest.mark.asyncio
async def test_reservation_gate_hits_internal_url(monkeypatch):
    """Regression: the gate must call /internal/{id}, not the JWT-protected /{id}.

    The pre-fix code was sending X-Internal-Token to the JWT-protected detail
    endpoint and getting a silent 401 every tick, which made the gate dead.
    """
    async with TestSessionLocal() as db:
        now = datetime.now(timezone.utc)
        reservation_id = uuid.uuid4()
        _, job = await _seed_version_and_job(db, scheduled_for=now, reservation_id=reservation_id)

        monkeypatch.setattr(
            "app.services.apply_scheduler.settings.internal_api_token", "token", raising=False
        )
        client = FakeClient(
            get_responses={
                str(reservation_id): FakeResponse(200, {"is_active": False}),
            },
        )
        await fire_job(db, job, client)

        assert len(client.gets) == 1
        url, headers = client.gets[0]
        assert "/internal/" in url
        assert url.endswith(f"/internal/{reservation_id}")
        assert headers.get("X-Internal-Token") == "token"


@pytest.mark.asyncio
async def test_reservation_gate_lets_no_job_through_when_token_missing(monkeypatch):
    """When internal_api_token is unset, the gate cannot ask, so the job is not fired
    and waits (issue #2254).

    The creator re-check is stubbed to allow, so the reservation gate is the only
    thing that can hold the job back.
    """
    _patch_creator_authorized(monkeypatch, allowed=True)
    async with TestSessionLocal() as db:
        now = datetime.now(timezone.utc)
        reservation_id = uuid.uuid4()
        _, job = await _seed_version_and_job(db, scheduled_for=now, reservation_id=reservation_id)

        monkeypatch.setattr(
            "app.services.apply_scheduler.settings.internal_api_token", "", raising=False
        )
        client = FakeClient()
        await fire_job(db, job, client)
        await db.refresh(job)
        assert (job.status, job.error, job.fired_at) == ("pending", None, None)
        # No GET should even be attempted when token is unset.
        assert client.gets == []
        # Nothing was sent to execution.
        assert client.posts == []


@pytest.mark.asyncio
async def test_reservation_gate_lets_no_job_through_on_403(monkeypatch):
    """A 403 from the reservations service must close the gate, not let through.

    The 403 body carries `is_active: True`, so only the status check can
    refuse it: a gate that read the body of a non-200 answer would fire. The
    creator re-check is stubbed to allow, so the reservation gate is what held the
    job back.
    """
    _patch_creator_authorized(monkeypatch, allowed=True)
    async with TestSessionLocal() as db:
        now = datetime.now(timezone.utc)
        reservation_id = uuid.uuid4()
        _, job = await _seed_version_and_job(db, scheduled_for=now, reservation_id=reservation_id)

        monkeypatch.setattr(
            "app.services.apply_scheduler.settings.internal_api_token", "token", raising=False
        )
        client = FakeClient(
            get_responses={str(reservation_id): FakeResponse(403, {"is_active": True})},
        )
        await fire_job(db, job, client)
        await db.refresh(job)
        assert (job.status, job.error, job.fired_at) == ("pending", None, None)
        assert len(client.gets) == 1
        # Nothing was sent to execution.
        assert client.posts == []


@pytest.mark.asyncio
async def test_fire_job_bails_when_already_claimed(monkeypatch):
    """Lost-race: if another replica flipped status to running first, bail without firing.

    Simulates the race by externally flipping the job to running before fire_job
    runs. fire_job's conditional UPDATE finds rowcount=0 and returns without
    calling execution.
    """
    async with TestSessionLocal() as db:
        now = datetime.now(timezone.utc)
        _, job = await _seed_version_and_job(db, scheduled_for=now)

        # Race winner: another replica claimed it.
        job.status = "running"
        await db.commit()
        original_status = job.status

        monkeypatch.setattr(
            "app.services.apply_scheduler.settings.internal_api_token", "token", raising=False
        )
        client = FakeClient(
            post_responses={
                "/execute/internal": FakeResponse(201, {"id": "deadbeef", "status": "SUCCESS"}),
            }
        )
        await fire_job(db, job, client)

        # No POST to execution; status unchanged from what the race winner set.
        assert client.posts == []
        await db.refresh(job)
        assert job.status == original_status


@pytest.mark.asyncio
async def test_fire_job_fails_when_version_was_deleted(monkeypatch):
    async with TestSessionLocal() as db:
        now = datetime.now(timezone.utc)
        version, job = await _seed_version_and_job(db, scheduled_for=now)
        # Simulate version deletion.
        await db.delete(version)
        await db.commit()

        monkeypatch.setattr(
            "app.services.apply_scheduler.settings.internal_api_token", "token", raising=False
        )
        _patch_creator_authorized(monkeypatch)
        client = FakeClient()
        await fire_job(db, job, client)
        await db.refresh(job)
        assert job.status == "failed"
        assert "no longer exists" in (job.error or "")


def _nested_config(levels: int) -> dict:
    """A config object `levels` levels deep (the object itself is level 1)."""
    value: object = "leaf"
    for _ in range(levels - 1):
        value = {"k": value}
    return {"deep": value}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "levels,refused",
    [(JSON_OBJECT_MAX_DEPTH, False), (JSON_OBJECT_MAX_DEPTH + 1, True), (300, True)],
    ids=["at-bound", "one-past", "300"],
)
async def test_fire_job_fails_a_version_stored_past_the_bound_without_calling_execution(
    monkeypatch, caplog, levels, refused
):
    """Issue #1842: a scheduled job whose version stores a config nested past the
    request bound fails with the fixed text the immediate apply answers, through the
    claim's terminal write, and execution is never called; a version at the bound still
    fires."""
    async with TestSessionLocal() as db:
        now = datetime.now(timezone.utc)
        version, job = await _seed_version_and_job(db, scheduled_for=now)
        version.config = _nested_config(levels)
        await db.commit()

        monkeypatch.setattr(
            "app.services.apply_scheduler.settings.internal_api_token", "token", raising=False
        )
        _patch_creator_authorized(monkeypatch)
        client = FakeClient(
            post_responses={
                "/execute/internal": FakeResponse(
                    201, {"id": str(uuid.uuid4()), "status": "SUCCESS"}
                ),
            }
        )
        caplog.set_level(logging.INFO)
        await fire_job(db, job, client)
        await db.refresh(job)
        warnings = [
            (r.levelno, r.version_id, r.device_id)
            for r in caplog.records
            if getattr(r, "action", None) == "config_version_too_deep"
        ]
        assert warnings == (
            [(logging.WARNING, str(version.id), str(version.device_id))] if refused else []
        )
        if refused:
            assert (job.status, job.error, job.run_id) == (
                "failed",
                STORED_CONFIG_TOO_DEEP_DETAIL,
                None,
            )
            assert job.fired_at is not None
            assert client.posts == []
        else:
            assert (job.status, job.error) == ("success", None)
            assert [body["method_kwargs"] for _url, body, _h in client.posts] == [
                _nested_config(levels)
            ]


@pytest.mark.asyncio
async def test_resweep_stale_running_requeues():
    """A row in `running` past the stale threshold with fired_at=None is re-queued."""
    async with TestSessionLocal() as db:
        # Seed stale: scheduled 10 minutes ago, never finished.
        stale_at = datetime.now(timezone.utc) - timedelta(minutes=10)
        version, job = await _seed_version_and_job(db, scheduled_for=stale_at)
        job.status = "running"
        await db.commit()

        affected = await _resweep_stale_running(db, datetime.now(timezone.utc))
        assert affected == 1
        await db.refresh(job)
        assert job.status == "pending"


@pytest.mark.asyncio
async def test_resweep_leaves_fresh_running_alone():
    """A row that just claimed `running` (scheduled_for recent) is not requeued."""
    async with TestSessionLocal() as db:
        # Seed fresh: scheduled 1 minute ago, running normally.
        fresh_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        _, job = await _seed_version_and_job(db, scheduled_for=fresh_at)
        job.status = "running"
        await db.commit()

        affected = await _resweep_stale_running(db, datetime.now(timezone.utc))
        assert affected == 0
        await db.refresh(job)
        assert job.status == "running"


@pytest.mark.asyncio
async def test_resweep_leaves_terminal_jobs_alone():
    """Terminal rows (fired_at set) must not be touched, even if scheduled_for is old."""
    async with TestSessionLocal() as db:
        stale_at = datetime.now(timezone.utc) - timedelta(minutes=20)
        _, job = await _seed_version_and_job(db, scheduled_for=stale_at)
        # Simulate a terminal flip on an old row.
        job.status = "success"
        job.fired_at = datetime.now(timezone.utc) - timedelta(minutes=15)
        await db.commit()

        affected = await _resweep_stale_running(db, datetime.now(timezone.utc))
        assert affected == 0
        await db.refresh(job)
        assert job.status == "success"


@pytest.mark.asyncio
async def test_mark_failed_in_fresh_session_records_failure():
    """Verify the fresh-session crash recorder writes a terminal `failed` row."""
    async with TestSessionLocal() as db:
        now = datetime.now(timezone.utc)
        _, job = await _seed_version_and_job(db, scheduled_for=now)
        job.status = "running"
        job.claimed_at = now
        await db.commit()
        job_id = job.id

    assert await _mark_failed_in_fresh_session(TestSessionLocal, job_id, now, "scheduler crash")

    async with TestSessionLocal() as db:
        refreshed = await db.get(DeviceConfigApplyJob, job_id)
        assert refreshed is not None
        assert refreshed.status == "failed"
        assert refreshed.error == "scheduler crash"
        assert refreshed.fired_at is not None


# --- _reservation_active direct branches ------------------------------------


class _RaisingGetClient:
    def __init__(self, exc):
        self._exc = exc

    async def get(self, url, headers=None, timeout=None):
        raise self._exc

    async def post(self, url, json=None, headers=None, timeout=None):
        raise self._exc


class _MalformedJSONResponse:
    def __init__(self, status_code=200):
        self.status_code = status_code
        self.text = "<<not json>>"

    def json(self, **_kwargs):
        raise ValueError("no json here")


@pytest.mark.asyncio
async def test_reservation_active_http_error_is_not_known(monkeypatch):
    import httpx

    monkeypatch.setattr(
        "app.services.apply_scheduler.settings.internal_api_token", "token", raising=False
    )
    client = _RaisingGetClient(httpx.ConnectError("down"))
    with pytest.raises(_ReservationNotKnown):
        await _reservation_active(client, uuid.uuid4())


@pytest.mark.asyncio
async def test_reservation_active_malformed_json_is_not_known(monkeypatch):
    monkeypatch.setattr(
        "app.services.apply_scheduler.settings.internal_api_token", "token", raising=False
    )

    class _Client:
        async def get(self, url, headers=None, timeout=None):
            return _MalformedJSONResponse(200)

    with pytest.raises(_ReservationNotKnown):
        await _reservation_active(_Client(), uuid.uuid4())


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [[{"is_active": True}], "true", 1, None])
async def test_reservation_active_answer_not_an_object_is_not_known(monkeypatch, body):
    """A 200 whose JSON is not an object is no answer, like any other unusable body
    (issues #1096, #2254)."""
    monkeypatch.setattr(
        "app.services.apply_scheduler.settings.internal_api_token", "token", raising=False
    )

    class _Resp:
        status_code = 200

        def json(self, **_kwargs):
            return body

    class _Client:
        async def get(self, url, headers=None, timeout=None):
            return _Resp()

    with pytest.raises(_ReservationNotKnown):
        await _reservation_active(_Client(), uuid.uuid4())


# --- _post_internal_execute direct branches ---------------------------------


def _make_job():
    return DeviceConfigApplyJob(
        id=uuid.uuid4(),
        claimed_at=datetime.now(timezone.utc),
        device_id=uuid.uuid4(),
        version_id=uuid.uuid4(),
        scheduled_for=datetime.now(timezone.utc),
        status="running",
        created_by=uuid.uuid4(),
        author_name="alice",
        dry_run=False,
    )


@pytest.mark.asyncio
async def test_post_internal_execute_http_error(monkeypatch):
    import httpx

    monkeypatch.setattr(
        "app.services.apply_scheduler.settings.internal_api_token", "token", raising=False
    )
    client = _RaisingGetClient(httpx.ConnectError("execution down"))
    status, run_id, error, _ = await _post_internal_execute(client, _make_job(), {"vlan": 1})
    assert status == "failed"
    assert run_id is None
    # Class name only (issue #1093): the exception text never reaches the row.
    assert error == "execution service unreachable (ConnectError)"


@pytest.mark.asyncio
async def test_post_internal_execute_error_body_not_json(monkeypatch):
    monkeypatch.setattr(
        "app.services.apply_scheduler.settings.internal_api_token", "token", raising=False
    )

    class _Client:
        async def post(self, url, json=None, headers=None, timeout=None):
            return _MalformedJSONResponse(503)

        async def get(self, url, headers=None, timeout=None):
            return FakeResponse(404, {})  # execution has no such run: it was never started

    status, run_id, error, _ = await _post_internal_execute(_Client(), _make_job(), {})
    assert status == "failed"
    assert error == "execution answered HTTP 503"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body, expected",
    [
        (
            {"detail": {"error": "driver_cannot_configure", "message": "No configure method."}},
            "execution answered HTTP 409: No configure method.",
        ),
        ({"detail": "Failed to fetch device: http://inventory:8000 refused"}, None),
    ],
)
async def test_post_internal_execute_refusal_stores_herd_text_only(monkeypatch, body, expected):
    """The job row's error is the status plus a structured detail's message,
    never a plain upstream string (issue #1093)."""
    import httpx

    monkeypatch.setattr(
        "app.services.apply_scheduler.settings.internal_api_token", "token", raising=False
    )

    class _Client:
        async def post(self, url, json=None, headers=None, timeout=None):
            return httpx.Response(409, json=body)

    status, run_id, error, _ = await _post_internal_execute(_Client(), _make_job(), {})
    assert status == "failed"
    assert run_id is None
    assert error == (expected or "execution answered HTTP 409")


@pytest.mark.asyncio
async def test_post_internal_execute_success_body_not_json(monkeypatch):
    monkeypatch.setattr(
        "app.services.apply_scheduler.settings.internal_api_token", "token", raising=False
    )

    class _Client:
        async def post(self, url, json=None, headers=None, timeout=None):
            return _MalformedJSONResponse(200)

    status, run_id, error, _ = await _post_internal_execute(_Client(), _make_job(), {})
    assert status == "failed"
    assert "malformed JSON" in error


@pytest.mark.asyncio
async def test_post_internal_execute_malformed_run_id_degrades_to_none(monkeypatch):
    monkeypatch.setattr(
        "app.services.apply_scheduler.settings.internal_api_token", "token", raising=False
    )
    client = FakeClient(
        post_responses={
            "/execute/internal": FakeResponse(200, {"id": "not-a-uuid", "status": "SUCCESS"}),
        }
    )
    status, run_id, error, _ = await _post_internal_execute(client, _make_job(), {})
    assert status == "success"
    assert run_id is None


@pytest.mark.asyncio
async def test_post_internal_execute_non_success_status(monkeypatch):
    monkeypatch.setattr(
        "app.services.apply_scheduler.settings.internal_api_token", "token", raising=False
    )
    client = FakeClient(
        post_responses={
            "/execute/internal": FakeResponse(
                200, {"id": None, "status": "FAILED", "error": "device unreachable"}
            ),
        }
    )
    status, run_id, error, _ = await _post_internal_execute(client, _make_job(), {})
    assert status == "failed"
    assert error == "device unreachable"


@pytest.mark.asyncio
async def test_post_internal_execute_missing_status_records_failed(monkeypatch):
    """Issue #720: a response body with no status key is never a success. The
    contract makes status required today, so this pins the safe default for
    the day it loosens."""
    monkeypatch.setattr(
        "app.services.apply_scheduler.settings.internal_api_token", "token", raising=False
    )
    run_id = "33333333-3333-3333-3333-333333333333"
    client = FakeClient(post_responses={"/execute/internal": FakeResponse(200, {"id": run_id})})
    status, got_run_id, error, _ = await _post_internal_execute(client, _make_job(), {})
    assert status == "failed"
    assert got_run_id == uuid.UUID(run_id)
    assert error == "execution returned non-success status"


@pytest.mark.asyncio
async def test_post_internal_execute_null_status_records_failed(monkeypatch):
    """An explicit null status takes the same path: str(None) is not SUCCESS."""
    monkeypatch.setattr(
        "app.services.apply_scheduler.settings.internal_api_token", "token", raising=False
    )
    client = FakeClient(
        post_responses={"/execute/internal": FakeResponse(200, {"id": None, "status": None})}
    )
    status, got_run_id, error, _ = await _post_internal_execute(client, _make_job(), {})
    assert status == "failed"
    assert got_run_id is None
    assert error == "execution returned non-success status"


# --- _mark_failed_in_fresh_session swallows secondary errors ----------------


@pytest.mark.asyncio
async def test_mark_failed_in_fresh_session_swallows_session_error():
    """If the fresh session itself raises, the recorder must not propagate."""

    class _BoomSession:
        async def __aenter__(self):
            raise RuntimeError("cannot open session")

        async def __aexit__(self, *a):
            return False

    def _factory():
        return _BoomSession()

    # Must not raise, and reports that nothing was recorded.
    assert (
        await _mark_failed_in_fresh_session(
            _factory, uuid.uuid4(), datetime.now(timezone.utc), "crash"
        )
        is False
    )


# --- run_scheduler_loop fires a due job -------------------------------------


@pytest.mark.asyncio
async def test_run_scheduler_loop_fires_due_jobs(monkeypatch):
    """One healthy tick: a due job is fetched and fire_job is invoked for it,
    then the loop is cancelled. Covers the due-job firing branch of the loop."""
    real_sleep = asyncio.sleep
    now = datetime.now(timezone.utc)
    async with TestSessionLocal() as db:
        _, job = await _seed_version_and_job(db, scheduled_for=now - timedelta(seconds=5))
        job_id = job.id

    fired: list[uuid.UUID] = []

    async def fake_resweep(db, now, **_):
        return 0

    async def fake_fire(db, job, client, *, claimed_at):
        fired.append(job.id)

    async def fake_sleep(seconds):
        await real_sleep(0)

    monkeypatch.setattr(apply_scheduler, "_resweep_stale_running", fake_resweep)
    monkeypatch.setattr(apply_scheduler, "fire_job", fake_fire)
    monkeypatch.setattr(apply_scheduler.asyncio, "sleep", fake_sleep)

    task = asyncio.create_task(apply_scheduler.run_scheduler_loop(TestSessionLocal))
    for _ in range(500):
        await real_sleep(0.001)
        if fired:
            break
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task

    assert job_id in fired


@pytest.mark.asyncio
async def test_run_scheduler_loop_recovers_when_fire_job_crashes(monkeypatch):
    """If fire_job raises for a due job, the loop logs it and records the failure
    via the fresh-session recorder, then continues (covers the crash branch)."""
    real_sleep = asyncio.sleep
    now = datetime.now(timezone.utc)
    async with TestSessionLocal() as db:
        _, job = await _seed_version_and_job(db, scheduled_for=now - timedelta(seconds=5))
        job_id = job.id

    recorded: list[uuid.UUID] = []

    async def fake_resweep(db, now, **_):
        return 0

    async def crashing_fire(db, job, client, *, claimed_at):
        raise RuntimeError("driver blew up")

    async def fake_mark_failed(session_factory, jid, claimed_at, error):
        recorded.append(jid)

    async def fake_sleep(seconds):
        await real_sleep(0)

    monkeypatch.setattr(apply_scheduler, "_resweep_stale_running", fake_resweep)
    monkeypatch.setattr(apply_scheduler, "fire_job", crashing_fire)
    monkeypatch.setattr(apply_scheduler, "_mark_failed_in_fresh_session", fake_mark_failed)
    monkeypatch.setattr(apply_scheduler.asyncio, "sleep", fake_sleep)

    task = asyncio.create_task(apply_scheduler.run_scheduler_loop(TestSessionLocal))
    for _ in range(500):
        await real_sleep(0.001)
        if recorded:
            break
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task

    assert job_id in recorded


@pytest.mark.asyncio
async def test_run_scheduler_loop_backs_off_on_db_failure_then_recovers(monkeypatch):
    """A failing tick (simulated DB outage) is caught by the outer except,
    backoff fires, and the next tick proceeds normally. Validates that the
    loop does not crash or busy-loop on transient DB errors."""
    real_sleep = asyncio.sleep  # captured before monkeypatching, used inside fake_sleep
    call_count = {"n": 0}
    sleeps: list[float] = []

    async def fake_due_jobs(db, now):
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise ConnectionError("simulated DB outage")
        return []

    async def fake_resweep(db, now, **_):
        return None

    slept_twice = asyncio.Event()

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) >= 2:
            slept_twice.set()
        await real_sleep(0)

    monkeypatch.setattr(apply_scheduler, "_due_jobs", fake_due_jobs)
    monkeypatch.setattr(apply_scheduler, "_resweep_stale_running", fake_resweep)
    monkeypatch.setattr(apply_scheduler.asyncio, "sleep", fake_sleep)

    task = asyncio.create_task(apply_scheduler.run_scheduler_loop(TestSessionLocal))

    # Both sleeps recorded (one per tick). Waiting on call_count would cancel between
    # the second _due_jobs return and the second sleep.
    await asyncio.wait_for(slept_twice.wait(), 30)

    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task

    assert call_count["n"] >= 2, (
        f"expected loop to survive failure and run a 2nd tick, got {call_count['n']}"
    )
    assert len(sleeps) >= 2, "expected at least 2 sleeps (one per tick)"
    assert sleeps[0] > sleeps[1], (
        "expected backoff to double after failed tick and reset on successful tick: "
        f"sleeps[0]={sleeps[0]} should exceed sleeps[1]={sleeps[1]}"
    )


# --- Fire-time driver-capability gate (issues #839/#840) --------------------


@pytest.mark.asyncio
async def test_fire_job_fails_when_driver_cannot_configure(monkeypatch):
    """A job whose device's CURRENT driver has no configure contract (e.g.
    queued before the schedule-time gate existed, or the driver was swapped
    after scheduling) fails at fire time with the pinned error and never
    calls execution."""
    async with TestSessionLocal() as db:
        now = datetime.now(timezone.utc)
        device, _version, job = await _seed_device_version_and_job(
            db, connection_type="Layer 3 Switch", scheduled_for=now
        )
        # Force fire_job's db.get(Device, ...) to issue a fresh, eager-joined
        # SELECT rather than returning the just-created, relationship-unloaded
        # object straight out of this session's identity map (this session
        # doubles as both the seeder and fire_job's caller, unlike production,
        # where the scheduler loop always uses its own fresh session). Expire
        # only `device`, not the whole session: expiring `job` too would make
        # fire_job's own `job.id` access hit the same sync-lazy-load trap.
        db.expire(device)

        monkeypatch.setattr(
            "app.services.apply_scheduler.settings.internal_api_token", "token", raising=False
        )
        _patch_creator_authorized(monkeypatch)
        client = FakeClient(
            post_responses={
                "/execute/internal": FakeResponse(201, {"id": "x", "status": "SUCCESS"}),
            }
        )
        await fire_job(db, job, client)
        await db.refresh(job)
        assert job.status == "failed"
        assert job.error == DRIVER_CANNOT_CONFIGURE_ERROR
        assert client.posts == []


@pytest.mark.asyncio
async def test_fire_job_proceeds_when_driver_can_configure(monkeypatch):
    """Control case: a Management-driver device is unaffected and still fires
    normally through to success."""
    async with TestSessionLocal() as db:
        now = datetime.now(timezone.utc)
        device, _version, job = await _seed_device_version_and_job(
            db, connection_type="Management", scheduled_for=now
        )
        db.expire(device)

        monkeypatch.setattr(
            "app.services.apply_scheduler.settings.internal_api_token", "token", raising=False
        )
        _patch_creator_authorized(monkeypatch)
        client = FakeClient(
            post_responses={
                "/execute/internal": FakeResponse(
                    201, {"id": "11111111-1111-1111-1111-111111111111", "status": "SUCCESS"}
                ),
            }
        )
        await fire_job(db, job, client)
        await db.refresh(job)
        assert job.status == "success"
        assert len(client.posts) == 1


@pytest.mark.asyncio
async def test_fire_job_unresolvable_device_is_left_to_existing_behavior(monkeypatch):
    """Pin today's behavior for a job whose device row cannot be resolved at
    all (issue #839's 'no driver resolvable' rule, extended: no Device row is
    an even more extreme case). The gate is a no-op and firing proceeds
    exactly as it did before this change, calling execution."""
    async with TestSessionLocal() as db:
        now = datetime.now(timezone.utc)
        # _seed_version_and_job uses a synthetic device_id with NO Device row.
        _, job = await _seed_version_and_job(db, scheduled_for=now)

        monkeypatch.setattr(
            "app.services.apply_scheduler.settings.internal_api_token", "token", raising=False
        )
        _patch_creator_authorized(monkeypatch)
        run_id = "22222222-2222-2222-2222-222222222222"
        client = FakeClient(
            post_responses={
                "/execute/internal": FakeResponse(201, {"id": run_id, "status": "SUCCESS"}),
            }
        )
        await fire_job(db, job, client)
        await db.refresh(job)
        assert job.status == "success"
        assert str(job.run_id) == run_id
        assert len(client.posts) == 1


# ---- stale sweep measured from the claim (issue #1089) ----


@pytest.mark.asyncio
async def test_claim_records_claimed_at(monkeypatch):
    async with TestSessionLocal() as db:
        now = datetime.now(timezone.utc)
        _, job = await _seed_version_and_job(db, scheduled_for=now - timedelta(hours=1))
        assert job.claimed_at is None
        _patch_creator_authorized(monkeypatch, allowed=False)
        await fire_job(db, job, FakeClient())
        await db.refresh(job)
        assert job.status == "skipped"
        claimed = job.claimed_at.replace(tzinfo=timezone.utc)
        assert now - timedelta(seconds=5) <= claimed <= datetime.now(timezone.utc)


@pytest.mark.asyncio
async def test_sweep_does_not_requeue_a_late_claimed_job_still_firing(monkeypatch):
    """A job scheduled an hour ago is claimed now (a backlog or an outage). While
    its execute call is in flight another scheduler's tick runs the sweep and then
    looks for due jobs: the job must stay running and be fired exactly once."""
    async with TestSessionLocal() as db:
        now = datetime.now(timezone.utc)
        _, job = await _seed_version_and_job(db, scheduled_for=now - timedelta(hours=1))
        _patch_creator_authorized(monkeypatch)
        seen: dict = {}
        posts: list = []

        async def execute_while_peer_ticks(client, fired_job, config):
            posts.append(fired_job.id)
            async with TestSessionLocal() as peer:
                seen["requeued"] = await _resweep_stale_running(peer, datetime.now(timezone.utc))
                seen["due"] = await _due_jobs(peer, datetime.now(timezone.utc))
                row = await peer.get(DeviceConfigApplyJob, fired_job.id)
                await peer.refresh(row)
                seen["status"] = row.status
            return "success", None, None

        monkeypatch.setattr(apply_scheduler, "_post_internal_execute", execute_while_peer_ticks)
        await fire_job(db, job, FakeClient())
        await db.refresh(job)

    assert seen == {"requeued": 0, "due": [], "status": "running"}
    assert posts == [job.id]
    assert job.status == "success"


@pytest.mark.asyncio
async def test_sweep_requeues_a_job_claimed_past_the_threshold_and_clears_the_claim():
    async with TestSessionLocal() as db:
        now = datetime.now(timezone.utc)
        _, job = await _seed_version_and_job(db, scheduled_for=now - timedelta(minutes=1))
        job.status = "running"
        job.claimed_at = now - timedelta(seconds=stale_running_after() + 1)
        await db.commit()

        affected = await _resweep_stale_running(db, now)
        assert affected == 1
        await db.refresh(job)
        assert job.status == "pending"
        assert job.claimed_at is None


@pytest.mark.asyncio
async def test_sweep_leaves_a_recent_claim_alone_whatever_its_scheduled_time():
    async with TestSessionLocal() as db:
        now = datetime.now(timezone.utc)
        _, job = await _seed_version_and_job(db, scheduled_for=now - timedelta(days=2))
        job.status = "running"
        job.claimed_at = now - timedelta(seconds=stale_running_after() - 1)
        await db.commit()

        assert await _resweep_stale_running(db, now) == 0
        await db.refresh(job)
        assert job.status == "running"


# ---- a scheduled success moves the current config pointer (issue #1094) ----


async def _pointer(device_id):
    async with TestSessionLocal() as s:
        device = await s.get(Device, device_id)
        return device.current_config_version_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("dry_run", "answer", "moves"),
    [
        (False, FakeResponse(201, {"id": str(uuid.uuid4()), "status": "SUCCESS"}), True),
        (True, FakeResponse(201, {"id": str(uuid.uuid4()), "status": "SUCCESS"}), False),
        (False, FakeResponse(201, {"id": str(uuid.uuid4()), "status": "FAILED"}), False),
        (False, FakeResponse(201, {"id": str(uuid.uuid4())}), False),
    ],
)
async def test_scheduled_apply_moves_pointer_only_on_a_real_success(
    monkeypatch, dry_run, answer, moves
):
    async with TestSessionLocal() as db:
        device, version, job = await _seed_device_version_and_job(
            db, connection_type="Management", scheduled_for=datetime.now(timezone.utc)
        )
        device_id, version_id = device.id, version.id
        # CFG-APPLY-6 moves this device's pointer only: another device stays unset.
        other_device, _, _ = await _seed_device_version_and_job(
            db, connection_type="Management", scheduled_for=datetime.now(timezone.utc)
        )
        other_device_id = other_device.id
        job.dry_run = dry_run
        await db.commit()
        db.expire(device)
        _patch_creator_authorized(monkeypatch)
        await fire_job(db, job, FakeClient(post_responses={"/execute/internal": answer}))
        await db.refresh(job)
        status = job.status
    assert status == ("success" if answer._body.get("status") == "SUCCESS" else "failed")
    assert await _pointer(device_id) == (version_id if moves else None)
    assert await _pointer(other_device_id) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize(
    ("named", "status"), [(True, "SUCCESS"), (False, "SUCCESS"), (True, "FAILED")]
)
async def test_a_scheduled_success_that_names_no_run_leaves_the_versions_last_run(
    monkeypatch, named, status, dry_run
):
    """CFG-SCHED-10: the version's last run is replaced only by a run the answer names, a
    dry run's too, and only by a success."""
    earlier, run_id = uuid.uuid4(), uuid.uuid4()
    answer = FakeResponse(201, {"id": str(run_id) if named else None, "status": status})
    async with TestSessionLocal() as db:
        device, version, job = await _seed_device_version_and_job(
            db, connection_type="Management", scheduled_for=datetime.now(timezone.utc)
        )
        version.last_apply_run_id, job.dry_run = earlier, dry_run
        await db.commit()
        db.expire(device)
        _patch_creator_authorized(monkeypatch)
        await fire_job(db, job, FakeClient(post_responses={"/execute/internal": answer}))
        await db.refresh(job)
        await db.refresh(version)
    assert job.status == status.lower()
    replaced = named and status == "SUCCESS"
    assert version.last_apply_run_id == (run_id if replaced else earlier)


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [["SUCCESS"], "SUCCESS", 7])
async def test_post_internal_execute_non_object_json_records_failed(monkeypatch, body):
    async with TestSessionLocal() as db:
        _, job = await _seed_version_and_job(db, scheduled_for=datetime.now(timezone.utc))
    client = FakeClient(post_responses={"/execute/internal": FakeResponse(201, None)})
    client._post["/execute/internal"]._body = body
    assert await _post_internal_execute(client, job, {}) == (
        "failed",
        None,
        "execution returned malformed JSON",
        None,
    )


# ---- the fire request carries the job's reservation (issue #1090) ----


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("tied", [True, False])
async def test_post_internal_execute_sends_the_job_reservation_id(monkeypatch, tied, dry_run):
    monkeypatch.setattr(
        "app.services.apply_scheduler.settings.internal_api_token", "token", raising=False
    )
    job = _make_job()
    job.dry_run = dry_run
    reservation_id = uuid.uuid4()
    job.reservation_id = reservation_id if tied else None
    run_id = uuid.uuid4()
    client = FakeClient(
        post_responses={
            "/execute/internal": FakeResponse(201, {"id": str(run_id), "status": "SUCCESS"})
        }
    )
    await _post_internal_execute(client, job, {"vlan": 7})
    [(url, body, headers)] = client.posts
    assert url.endswith("/execute/internal")
    assert headers == {"X-Internal-Token": "token"}
    assert body == {
        "device_id": str(job.device_id),
        "action": "configure",
        "user_id": str(job.created_by),
        "method_kwargs": {"vlan": 7},
        "dry_run": dry_run,
        "reservation_id": str(reservation_id) if tied else None,
        "config_version_id": str(job.version_id),
        # The run's id is this claim's, so its outcome can be asked for (CFG-STATE-10),
        # and execution starts it within a minute of the claim or never (CFG-EXEC-23).
        "run_id": str(apply_scheduler._run_id(job.id, job.claimed_at)),
        "start_by": (job.claimed_at + timedelta(seconds=60)).isoformat(),
    }


# ---- scoping: each job write changes the named job only (CFG-STATE-2, CFG-STATE-5) ----


async def _job_row(job_id):
    async with TestSessionLocal() as s:
        job = await s.get(DeviceConfigApplyJob, job_id)
        return job.status, job.claimed_at, job.fired_at, job.error


@pytest.mark.asyncio
async def test_claim_takes_only_the_job_being_fired(monkeypatch):
    """CFG-STATE-2: the claim is a compare-and-swap on this job's row. A second due
    job, pending beside it, is still pending and unclaimed after the first fires."""
    async with TestSessionLocal() as db:
        now = datetime.now(timezone.utc)
        _, job = await _seed_version_and_job(db, scheduled_for=now)
        _, other = await _seed_version_and_job(db, scheduled_for=now)
        other_id = other.id
        monkeypatch.setattr(
            "app.services.apply_scheduler.settings.internal_api_token", "token", raising=False
        )
        _patch_creator_authorized(monkeypatch)
        client = FakeClient(
            post_responses={"/execute/internal": FakeResponse(201, {"status": "SUCCESS"})}
        )
        await fire_job(db, job, client)
        await db.refresh(job)
        assert job.status == "success"
    assert await _job_row(other_id) == ("pending", None, None, None)


@pytest.mark.asyncio
async def test_mark_failed_in_fresh_session_writes_only_the_named_job():
    async with TestSessionLocal() as db:
        now = datetime.now(timezone.utc)
        _, job = await _seed_version_and_job(db, scheduled_for=now)
        _, other = await _seed_version_and_job(db, scheduled_for=now)
        # Both claimed at the same instant: only the job id tells them apart.
        job.status = "running"
        other.status = "running"
        job.claimed_at = other.claimed_at = now
        await db.commit()
        job_id, other_id = job.id, other.id

    await _mark_failed_in_fresh_session(TestSessionLocal, job_id, now, "scheduler crash")

    status, _, fired_at, error = await _job_row(job_id)
    assert (status, error) == ("failed", "scheduler crash")
    assert fired_at is not None
    status, claimed, fired_at, error = await _job_row(other_id)
    assert (status, fired_at, error) == ("running", None, None)
    assert claimed is not None


@pytest.mark.asyncio
async def test_sweep_requeues_only_running_jobs_that_never_finished():
    """CFG-STATE-5: of four jobs scheduled long ago (the two running ones also
    claimed long ago), only the one still `running` with no `fired_at` returns to
    pending. A cancelled job (which has no `fired_at`) stays
    cancelled, a pending job is not counted, and a running row that has a
    `fired_at` is left alone."""
    long_ago = datetime.now(timezone.utc) - timedelta(minutes=30)
    async with TestSessionLocal() as db:
        rows = {}
        for name, status, fired in (
            ("stale", "running", None),
            ("cancelled", "cancelled", None),
            ("pending", "pending", None),
            ("finished", "running", long_ago),
        ):
            _, job = await _seed_version_and_job(db, scheduled_for=long_ago)
            job.status = status
            job.claimed_at = long_ago if status == "running" else None
            job.fired_at = fired
            rows[name] = job.id
        await db.commit()

        assert await _resweep_stale_running(db, datetime.now(timezone.utc)) == 1

    assert (await _job_row(rows["stale"]))[:2] == ("pending", None)
    assert (await _job_row(rows["cancelled"]))[0] == "cancelled"
    assert (await _job_row(rows["pending"]))[0] == "pending"
    assert (await _job_row(rows["finished"]))[0] == "running"


# ---- every job status write is a compare-and-swap on its from-status (issue #1834) ----

# The claim this scheduler made, and another one: a job the stale sweep re-queued
# and another scheduler claimed again carries the other claim's time.
_OURS = datetime(2026, 1, 1, 12, 0, 0, 123456, tzinfo=timezone.utc)
_THEIRS = datetime(2026, 1, 1, 12, 0, 0, 654321, tzinfo=timezone.utc)
_EARLIER_FIRE = datetime(2026, 1, 1, 11, 0, tzinfo=timezone.utc)
_ADMIN = {"sub": "00000000-0000-0000-0000-00000000a001", "role": "admin", "username": "a"}

# Each starting row: (status, claimed_at, fired_at, error).
_START_ROWS = {
    "pending": ("pending", None, None, None),
    "running under this claim": ("running", _OURS, None, None),
    "running under another claim": ("running", _THEIRS, None, None),
    "running with no claim time": ("running", None, None, None),
    "success": ("success", _OURS, _EARLIER_FIRE, None),
    "failed": ("failed", _OURS, _EARLIER_FIRE, "execution returned non-success status"),
    "skipped": ("skipped", _OURS, _EARLIER_FIRE, "reservation not currently active"),
    "cancelled": ("cancelled", None, None, None),
    # No writer leaves a pending job with a claim time or a fire time (the stale sweep
    # clears the claim and moves only a job with none); these two pin the terminal
    # write's guard on a re-queue to exactly the row the sweep writes.
    "pending with a claim time": ("pending", _THEIRS, None, None),
    "pending with a fire time": ("pending", None, _EARLIER_FIRE, None),
}


async def _claim(job_id):
    async with TestSessionLocal() as db:
        job = await db.get(DeviceConfigApplyJob, job_id)
        await fire_job(db, job, FakeClient(), claimed_at=_OURS)


async def _cancel(job_id):
    from app.routers.apply_jobs import cancel_apply_job  # noqa: PLC0415
    from fastapi import HTTPException  # noqa: PLC0415

    async with TestSessionLocal() as db:
        with contextlib.suppress(HTTPException):
            await cancel_apply_job(job_id, payload=_ADMIN, db=db)


async def _sweep(job_id):
    async with TestSessionLocal() as db:
        # Every running row here was claimed (or, unclaimed, scheduled) long before.
        await _resweep_stale_running(db, datetime.now(timezone.utc) + timedelta(days=400))


async def _terminal_write(job_id):
    async with TestSessionLocal() as db:
        await apply_scheduler._finish(db, job_id, _OURS, "success", None, uuid.uuid4())
        await db.commit()


async def _crash_write(job_id):
    await _mark_failed_in_fresh_session(TestSessionLocal, job_id, _OURS, "scheduler crash")


async def _unanswered(job_id):
    async with TestSessionLocal() as db:
        job = await db.get(DeviceConfigApplyJob, job_id)
        await apply_scheduler._put_back(db, job, _OURS, "not asked")


# writer: (the call, {starting row it moves: the status it leaves}); every other
# starting row is left exactly as it was.
_WRITERS = {
    # A claim that wins ends skipped (the creator check says no), unless the job
    # already carries a fire time: then the terminal write refuses it and the claim
    # leaves it running under this claim, for the stale sweep.
    "claim": (
        _claim,
        {
            "pending": "skipped",
            "pending with a claim time": "skipped",
            "pending with a fire time": "running",
        },
    ),
    "cancel": (
        _cancel,
        {
            "pending": "cancelled",
            "pending with a claim time": "cancelled",
            "pending with a fire time": "cancelled",
        },
    ),
    "stale sweep": (
        _sweep,
        {
            "running under this claim": "pending",
            "running under another claim": "pending",
            "running with no claim time": "pending",
        },
    ),
    # The terminal write also lands on a job the stale sweep re-queued (pending, no
    # claim time, no fire time) that nobody has claimed since (CFG-STATE-7).
    "terminal write": (
        _terminal_write,
        {"running under this claim": "success", "pending": "success"},
    ),
    # Putting a job back is strict too: only a job running under this claim.
    "put back": (_unanswered, {"running under this claim": "pending"}),
    # The crash write stays strict: only a job running under this claim.
    "crash write": (_crash_write, {"running under this claim": "failed"}),
}


def _naive(value):
    return value.replace(tzinfo=None) if value is not None else None


@pytest.mark.asyncio
@pytest.mark.parametrize("start", list(_START_ROWS))
@pytest.mark.parametrize("writer", list(_WRITERS))
async def test_each_job_status_write_moves_only_the_status_it_moves_from(
    monkeypatch, writer, start
):
    """CFG-STATE-2 to CFG-STATE-8: every writer of a job's status, against every
    status the job can hold (a running job under this claim, another claim, or none),
    changes the row only from the status it moves from, and leaves every other row
    exactly as it was. A second job beside it is never touched."""
    # The claim's own finish: the creator check says no, so a won claim ends skipped
    # with no call to execution.
    _patch_creator_authorized(monkeypatch, allowed=False)
    status, claimed_at, fired_at, error = _START_ROWS[start]
    async with TestSessionLocal() as db:
        _, job = await _seed_version_and_job(
            db, scheduled_for=datetime.now(timezone.utc) - timedelta(minutes=1)
        )
        _, other = await _seed_version_and_job(
            db, scheduled_for=datetime.now(timezone.utc) - timedelta(minutes=1)
        )
        job.status, job.claimed_at, job.fired_at, job.error = status, claimed_at, fired_at, error
        other.status, other.claimed_at = "running", _OURS
        await db.commit()
        job_id, other_id = job.id, other.id

    call, moves = _WRITERS[writer]
    await call(job_id)

    after = await _job_row(job_id)
    if start in moves:
        assert after[0] == moves[start]
    else:
        assert after == (status, _naive(claimed_at), _naive(fired_at), error)
    if writer != "stale sweep":
        assert await _job_row(other_id) == ("running", _naive(_OURS), None, None)


def _raising_fire(raise_for: set, exc: Exception, before_raise=None):
    """fire_job for the jobs in `raise_for` raises `exc` (after `before_raise`, if
    given) before its claim, as a claim statement that fails would; every other job
    is fired for real."""
    real = apply_scheduler.fire_job

    async def fire(db, job, client, *, claimed_at):
        if job.id in raise_for:
            if before_raise is not None:
                await before_raise(job.id)
            raise exc
        await real(db, job, client, claimed_at=claimed_at)

    return fire


_CLAIM_ERROR = OperationalError("UPDATE device_config_apply_jobs", {}, Exception("lost"))


def _execute_answering(answer: FakeResponse) -> FakeClient:
    return FakeClient(post_responses={"/execute/internal": answer})


@pytest.mark.asyncio
async def test_a_job_cancelled_between_the_listing_and_a_claim_that_raises_stays_cancelled(
    monkeypatch,
):
    """The user cancels a listed job (the cancel's compare-and-swap wins, a 204), then
    its claim raises: the crash write finds no job running under this claim, so the job
    stays cancelled, with no error and no fire time (CFG-STATE-4, CFG-STATE-8)."""
    async with TestSessionLocal() as db:
        _, job = await _seed_version_and_job(
            db, scheduled_for=datetime.now(timezone.utc) - timedelta(seconds=5)
        )
        job_id = job.id
    listed = await apply_scheduler._list_due_job_ids(TestSessionLocal, datetime.now(timezone.utc))
    assert listed == [job_id]

    monkeypatch.setattr(
        apply_scheduler, "fire_job", _raising_fire({job_id}, _CLAIM_ERROR, before_raise=_cancel)
    )
    await apply_scheduler._fire_jobs(TestSessionLocal, listed, FakeClient())

    assert await _job_row(job_id) == ("cancelled", None, None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("first_raises", ["before its claim", "after its claim"])
async def test_a_batch_whose_first_job_raises_still_claims_and_fires_the_next(
    monkeypatch, first_raises
):
    """One job's failure never fails another job's claim (CFG-SCHED-2, CFG-STATE-8):
    the second job is claimed and fired. The first stays pending when its claim
    raised, and is recorded failed with `scheduler crash` when it raised after its
    claim."""
    monkeypatch.setattr(
        "app.services.apply_scheduler.settings.internal_api_token", "token", raising=False
    )
    _patch_creator_authorized(monkeypatch)
    now = datetime.now(timezone.utc)
    async with TestSessionLocal() as db:
        _, first = await _seed_version_and_job(db, scheduled_for=now - timedelta(seconds=20))
        _, second = await _seed_version_and_job(db, scheduled_for=now - timedelta(seconds=10))
        first_id, second_id = first.id, second.id
    listed = await apply_scheduler._list_due_job_ids(TestSessionLocal, now)
    assert listed == [first_id, second_id]

    client = _execute_answering(FakeResponse(201, {"status": "SUCCESS"}))
    if first_raises == "before its claim":
        monkeypatch.setattr(apply_scheduler, "fire_job", _raising_fire({first_id}, _CLAIM_ERROR))
    else:
        real_execute = apply_scheduler._post_internal_execute

        async def execute(client, job, config):
            if job.id == first_id:
                raise RuntimeError("raised after the claim")
            return await real_execute(client, job, config)

        monkeypatch.setattr(apply_scheduler, "_post_internal_execute", execute)
    await apply_scheduler._fire_jobs(TestSessionLocal, listed, client)

    status, claimed, fired, error = await _job_row(first_id)
    if first_raises == "before its claim":
        assert (status, claimed, fired, error) == ("pending", None, None, None)
    else:
        assert (status, error) == ("failed", "scheduler crash")
        assert claimed is not None and fired is not None
    status, _, fired, error = await _job_row(second_id)
    assert (status, error) == ("success", None)
    assert fired is not None
    assert [body["device_id"] for _, body, _ in client.posts][-1] == str(second.device_id)


@pytest.mark.asyncio
async def test_a_terminal_write_refused_at_its_flush_leaves_the_job_to_be_settled(monkeypatch):
    """A terminal write the database refuses inside a flush rolls the job's session
    back. The run has ended and execution knows how, so the job is not recorded as a
    crash (issue #2296): it stays `running` for `_settle_sent_jobs`, and nothing of the
    refused outcome is stored."""
    _patch_creator_authorized(monkeypatch)
    async with TestSessionLocal() as db:
        device, version, job = await _seed_device_version_and_job(
            db, connection_type="Management", scheduled_for=datetime.now(timezone.utc)
        )
        device_id, version_id, job_id = device.id, version.id, job.id

    async def refused_pointer_move(db, device_id, version_id, applied_at):
        # An ORM change the database refuses (NOT NULL) when the commit flushes it.
        (await db.get(Device, device_id)).name = None

    monkeypatch.setattr(apply_scheduler, "move_current_config_pointer", refused_pointer_move)
    run_id = str(uuid.uuid4())
    await apply_scheduler._fire_jobs(
        TestSessionLocal,
        [job_id],
        _execute_answering(FakeResponse(201, {"id": run_id, "status": "SUCCESS"})),
    )

    status, claimed, fired, error = await _job_row(job_id)
    assert (status, error) == ("running", None)
    assert claimed is not None and fired is None
    async with TestSessionLocal() as s:
        stored = await s.get(DeviceConfigApplyJob, job_id)
        assert stored.run_id is None
        assert (await s.get(DeviceConfigVersion, version_id)).last_apply_run_id is None
    assert await _pointer(device_id) is None


async def _reclaim_as_another_scheduler(job_id):
    """Another scheduler, from a session of its own, claims the job again (as after
    the stale sweep re-queued it)."""
    async with TestSessionLocal() as other:
        await other.execute(
            update(DeviceConfigApplyJob)
            .where(DeviceConfigApplyJob.id == job_id)
            .values(status="running", claimed_at=_THEIRS)
        )
        await other.commit()


# Each reachable exit of fire_job after its claim: the step patched to re-claim the
# job just before the exit's terminal write, and the device's driver connection type.
# The "version gone" exit is not here: a version's apply jobs are deleted with it
# (ON DELETE CASCADE), so on a database that enforces the foreign key no job row is
# left for that write to find.
_EXITS = ("reservation inactive", "creator unauthorized", "driver cannot configure")
_EXITS += ("execute success", "execute failure")


def _patch_exit_with_a_reclaim(monkeypatch, exit_name, job_id):
    """Patch fire_job's steps so another scheduler re-claims the job inside the last
    patched step before the chosen exit. The driver gate is synchronous and its
    device read is the session's own, so for that exit the re-claim runs inside the
    creator check, the last step before it that can await another session; nothing
    between the two writes the job."""

    async def reservation_check(client, reservation_id):
        await _reclaim_as_another_scheduler(job_id)
        return False

    async def creator_check(job):
        if exit_name in ("creator unauthorized", "driver cannot configure"):
            await _reclaim_as_another_scheduler(job_id)
        return exit_name != "creator unauthorized"

    async def execute(client, job, config):
        await _reclaim_as_another_scheduler(job_id)
        if exit_name == "execute success":
            return "success", uuid.uuid4(), None
        return "failed", None, "execution returned non-success status"

    monkeypatch.setattr(apply_scheduler, "_reservation_active", reservation_check)
    monkeypatch.setattr(apply_scheduler, "_creator_still_authorized", creator_check)
    monkeypatch.setattr(apply_scheduler, "_post_internal_execute", execute)


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_name", _EXITS)
async def test_a_terminal_write_for_a_job_no_longer_this_claims_stores_nothing(
    monkeypatch, exit_name
):
    """At every exit of fire_job, a job another scheduler claimed since (after the
    stale sweep re-queued it) is that claim's: this claim's terminal write is not
    written over its row, and neither the version's run nor the device's pointer
    moves (CFG-STATE-6, CFG-STATE-7)."""
    connection_type = "Layer 3 Switch" if exit_name == "driver cannot configure" else "Management"
    async with TestSessionLocal() as db:
        device, version, job = await _seed_device_version_and_job(
            db, connection_type=connection_type, scheduled_for=datetime.now(timezone.utc)
        )
        if exit_name == "reservation inactive":
            job.reservation_id = uuid.uuid4()
            await db.commit()
        device_id, version_id, job_id = device.id, version.id, job.id

    _patch_exit_with_a_reclaim(monkeypatch, exit_name, job_id)
    async with TestSessionLocal() as db:
        job = await db.get(DeviceConfigApplyJob, job_id)
        await fire_job(db, job, FakeClient(), claimed_at=_OURS)

    assert await _job_row(job_id) == ("running", _naive(_THEIRS), None, None)
    async with TestSessionLocal() as s:
        assert (await s.get(DeviceConfigApplyJob, job_id)).run_id is None
        assert (await s.get(DeviceConfigVersion, version_id)).last_apply_run_id is None
    assert await _pointer(device_id) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_name", _EXITS)
async def test_each_exit_without_a_reclaim_stores_its_outcome(monkeypatch, exit_name):
    """The control for the test above: the same patched steps with no re-claim, so
    each exit's terminal write is what stores the job's outcome (the parametrized
    exits above are reached, not cut short)."""
    connection_type = "Layer 3 Switch" if exit_name == "driver cannot configure" else "Management"
    async with TestSessionLocal() as db:
        _, _, job = await _seed_device_version_and_job(
            db, connection_type=connection_type, scheduled_for=datetime.now(timezone.utc)
        )
        if exit_name == "reservation inactive":
            job.reservation_id = uuid.uuid4()
            await db.commit()
        job_id = job.id

    _patch_exit_with_a_reclaim(monkeypatch, exit_name, uuid.uuid4())  # re-claims no row
    async with TestSessionLocal() as db:
        job = await db.get(DeviceConfigApplyJob, job_id)
        await fire_job(db, job, FakeClient(), claimed_at=_OURS)

    expected = {
        "reservation inactive": ("skipped", "reservation not currently active"),
        "creator unauthorized": ("skipped", CREATOR_UNAUTHORIZED_ERROR),
        "driver cannot configure": ("failed", DRIVER_CANNOT_CONFIGURE_ERROR),
        "execute success": ("success", None),
        "execute failure": ("failed", "execution returned non-success status"),
    }[exit_name]
    status, _, fired_at, error = await _job_row(job_id)
    assert (status, error) == expected
    assert fired_at is not None


@pytest.mark.asyncio
async def test_a_job_the_sweep_requeued_during_its_execute_keeps_this_claims_outcome(
    monkeypatch,
):
    """The stale sweep re-queues the job while its execute call is out and nobody
    claims it again: the outcome the execute call gave is stored in full (the job
    row, the version's run, the device's pointer), and the next tick finds nothing to
    fire, so the configuration is applied once (CFG-STATE-7)."""
    _patch_creator_authorized(monkeypatch)
    async with TestSessionLocal() as db:
        device, version, job = await _seed_device_version_and_job(
            db, connection_type="Management", scheduled_for=datetime.now(timezone.utc)
        )
        device_id, version_id, job_id = device.id, version.id, job.id
    run_id = uuid.uuid4()
    executes = []

    async def execute_while_requeued(client, fired_job, config):
        executes.append(fired_job.id)
        if len(executes) == 1:
            async with TestSessionLocal() as other:
                # Another replica's tick, past the stale threshold of this claim.
                requeued = await _resweep_stale_running(
                    other, datetime.now(timezone.utc) + timedelta(seconds=400)
                )
            assert requeued == 1
            assert (await _job_row(job_id))[:2] == ("pending", None)
        return "success", run_id, None

    monkeypatch.setattr(apply_scheduler, "_post_internal_execute", execute_while_requeued)
    for _ in range(2):  # two ticks
        listed = await apply_scheduler._list_due_job_ids(
            TestSessionLocal, datetime.now(timezone.utc)
        )
        await apply_scheduler._fire_jobs(TestSessionLocal, listed, FakeClient())

    assert executes == [job_id]
    status, _, fired_at, error = await _job_row(job_id)
    assert (status, error) == ("success", None)
    assert fired_at is not None
    async with TestSessionLocal() as s:
        assert (await s.get(DeviceConfigApplyJob, job_id)).run_id == run_id
        assert (await s.get(DeviceConfigVersion, version_id)).last_apply_run_id == run_id
    assert await _pointer(device_id) == version_id
