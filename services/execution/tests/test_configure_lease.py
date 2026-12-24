"""One configure at a time per device, a send that must start by a moment, and a run asked
for by the id its sender chose (issues #2296 and #2301; CFG-EXEC-22, CFG-EXEC-23,
CFG-RUN-12).

Functional, through the real routes on SQLite with the inventory reads and the driver
stubbed; `test_configure_lease_live_pg.py` puts contenders on PostgreSQL. A driver call
that is "still running" is one held in the worker thread on an event, never by a sleep.
"""

import asyncio
import threading
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.configure_lease import ConfigureLease
from app.models.execution_run import ExecutionRun
from app.routers import executions as ex_router
from app.routers.executions import get_current_user_payload, require_admin
from app.services import configure_lease, driver_loader, driver_sandbox
from app.services import execution_service as ex_service
from herd_common.configure_runs import CONFIGURE_PREPARATION_SECONDS, configure_run_bound_seconds
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

ADMIN = {"sub": str(uuid.uuid4()), "username": "admin", "role": "admin"}
TOKEN = {"X-Internal-Token": "test-token"}
OK = {"success": True, "output": None, "duration_ms": 1}


class Driver:
    """The stubbed sandbox call: answers `result`, or waits in its thread when `held`."""

    def __init__(self):
        self.calls: list[str] = []
        self.result: dict | Exception = OK
        self.held = False
        self.started, self.go_on = threading.Event(), threading.Event()

    def __call__(self, *, action, **_kwargs):
        self.calls.append(action)
        if self.held:
            self.held = False
            self.started.set()
            assert self.go_on.wait(30)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


@pytest.fixture
async def lab(monkeypatch, tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/runs.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def session():
        async with sessions() as db:
            yield db

    async def device(device_id):
        return {
            "id": str(device_id),
            "name": "dev",
            "driver_id": str(uuid.uuid4()),
            "driver_name": "drv",
            "connection_type": "Management",
            "template_id": "t",
        }

    driver = Driver()
    monkeypatch.setattr(ex_router, "fetch_device", device)
    monkeypatch.setattr(ex_router, "fetch_template", AsyncMock(return_value={"sections": []}))
    monkeypatch.setattr(ex_service, "load_driver", AsyncMock(return_value="/tmp/driver"))
    monkeypatch.setattr(ex_service, "get_driver_metadata", AsyncMock(return_value={}))
    monkeypatch.setattr(ex_service, "execute_driver_method", driver)
    app.dependency_overrides[get_current_user_payload] = lambda: ADMIN
    app.dependency_overrides[require_admin] = lambda: ADMIN
    app.dependency_overrides[get_db] = session
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        client.sessions, client.driver, client.device_id = sessions, driver, str(uuid.uuid4())
        yield client
    driver.go_on.set()  # a failed test leaves no worker thread waiting
    app.dependency_overrides.clear()
    await engine.dispose()


async def _send(lab, path="/execute/internal", **body):
    body = {
        "device_id": lab.device_id,
        "action": "configure",
        "user_id": ADMIN["sub"],
        "method_kwargs": {},
        **body,
    }
    return await lab.post(path, json=body, headers=TOKEN)


async def _rows(lab, model) -> list:
    async with lab.sessions() as db:
        return list((await db.execute(select(model))).scalars())


async def _hold(lab, *, until: timedelta) -> uuid.UUID:
    """Another run's lease on the device, ending `until` from now."""
    holder = uuid.uuid4()
    async with lab.sessions() as db:
        held_until = datetime.now(timezone.utc) + until
        device_id = uuid.UUID(lab.device_id)
        db.add(ConfigureLease(device_id=device_id, holder=holder, held_until=held_until))
        await db.commit()
    return holder


async def _failed_run(lab) -> str:
    lab.driver.result = {**OK, "success": False, "error": "boom"}
    run = (await _send(lab)).json()
    assert run["status"] == "FAILED"
    lab.driver.result = OK
    lab.driver.calls.clear()
    return run["id"]


@pytest.mark.parametrize("sender", ["/execute", "/execute/internal", "retry"])
async def test_a_second_configure_of_a_busy_device_is_refused_before_anything(lab, sender):
    """Every way to send a configure: a fixed 409, no run row, no driver call, and the
    lease of the one that is running untouched. Another device is not concerned."""
    original = await _failed_run(lab)
    before = len(await _rows(lab, ExecutionRun))
    lab.driver.held = True
    first = asyncio.create_task(_send(lab))
    assert await asyncio.to_thread(lab.driver.started.wait, 30)
    [lease] = await _rows(lab, ConfigureLease)
    if sender == "retry":
        second = await lab.post(f"/runs/{original}/retry")
    else:
        second = await _send(lab, sender)
    assert (second.status_code, second.json()["detail"]) == (
        409,
        {
            "error": "device_configure_in_progress",
            "message": (
                "Another configuration is being applied to this device, so this one was not "
                "sent. Try again when it has finished."
            ),
        },
    )
    other = await _send(lab, device_id=str(uuid.uuid4()))
    assert other.json()["status"] == "SUCCESS"
    assert len(await _rows(lab, ExecutionRun)) == before + 2
    assert lab.driver.calls == ["configure", "configure"]
    [still] = await _rows(lab, ConfigureLease)
    assert (still.holder, still.held_until) == (lease.holder, lease.held_until)
    lab.driver.go_on.set()
    answer = (await first).json()
    assert answer["status"] == "SUCCESS"
    assert str(lease.holder) == answer["id"]
    assert (await _send(lab)).json()["status"] == "SUCCESS"


@pytest.mark.parametrize("other", [{"action": "status"}, {"action": "login"}, {"dry_run": True}])
async def test_nothing_but_a_real_configure_meets_the_lease(lab, monkeypatch, other):
    """Another action, or a dry run, runs on a held device, and takes no lease itself."""
    holder = await _hold(lab, until=timedelta(minutes=5))
    monkeypatch.setattr(
        ex_service, "get_driver_metadata", AsyncMock(return_value={"supports_dry_run": True})
    )
    assert (await _send(lab, "/execute", **other)).json()["status"] == "SUCCESS"
    [lease] = await _rows(lab, ConfigureLease)
    assert lease.holder == holder


@pytest.mark.parametrize(
    "ending",
    ["success", "driver failure", "driver raises", "load fails", "load raises", "config refused"],
)
async def test_the_device_is_free_when_the_run_ends(lab, monkeypatch, ending):
    if ending == "driver failure":
        lab.driver.result = {**OK, "success": False, "error": "timed out after 30s"}
    elif ending == "driver raises":
        lab.driver.result = OSError("fork")
    elif ending.startswith("load"):
        error = driver_loader.DriverPackageError if ending == "load fails" else KeyError
        monkeypatch.setattr(ex_service, "load_driver", AsyncMock(side_effect=error("x")))
    kwargs = {"no_such_key": 1} if ending == "config refused" else {}
    resp = await _send(lab, method_kwargs=kwargs)
    assert resp.status_code == (422 if ending == "config refused" else 201)
    [run] = await _rows(lab, ExecutionRun)
    assert run.status == {"success": "SUCCESS", "driver failure": "TIMEOUT"}.get(ending, "FAILED")
    assert await _rows(lab, ConfigureLease) == []


async def test_a_run_row_the_database_refused_leaves_the_device_free(lab):
    """The row's INSERT fails, and with it the transaction the release would have used."""
    run_id = str(uuid.uuid4())
    assert (await _send(lab, run_id=run_id)).status_code == 201
    with pytest.raises(IntegrityError):
        await _send(lab, run_id=run_id)
    assert await _rows(lab, ConfigureLease) == []
    assert (await _send(lab)).json()["status"] == "SUCCESS"


async def test_a_cancelled_request_keeps_the_device_while_its_driver_call_runs(lab):
    """The worker thread is not cancelled with the request, so the device is still being
    configured: the lease stays, and ends by itself."""
    lab.driver.held = True
    request = asyncio.create_task(_send(lab))
    assert await asyncio.to_thread(lab.driver.started.wait, 30)
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    assert len(await _rows(lab, ConfigureLease)) == 1
    assert (await _send(lab)).status_code == 409
    lab.driver.go_on.set()


async def test_a_cancelled_holder_releases_nothing(lab):
    """The same outside a request, whose own cancel scope would cancel a release as well: a
    cancellation leaves the lease by decision, not because the release was cut off."""
    device_id, holding = uuid.UUID(lab.device_id), asyncio.Event()

    async def hold():
        async with lab.sessions() as db:
            async with configure_lease.device_lease(db, device_id, uuid.uuid4()):
                holding.set()
                await asyncio.Event().wait()

    task = asyncio.create_task(hold())
    await holding.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(await _rows(lab, ConfigureLease)) == 1


async def test_a_lease_nobody_released_ends_at_its_bound(lab):
    """The process that held it died. Before the bound the device is held, after it the
    next configure takes the lease over."""
    old = await _hold(lab, until=timedelta(seconds=60))
    assert (await _send(lab)).status_code == 409
    async with lab.sessions() as db:
        lease = await db.get(ConfigureLease, uuid.UUID(lab.device_id))
        lease.held_until = datetime.now(timezone.utc) - timedelta(seconds=1)
        await db.commit()
    run = (await _send(lab)).json()
    assert (run["status"], run["id"] != str(old)) == ("SUCCESS", True)


@pytest.mark.parametrize(
    "what", ["taken over", "too short", "too short for an install", "a wait for a thread"]
)
async def test_no_driver_call_starts_that_its_lease_could_not_cover(lab, monkeypatch, what):
    """After the driver was loaded, and again in the worker thread: with no time left for a
    whole call the run fails and says nothing was sent."""
    device_id = uuid.UUID(lab.device_id)
    spare = timedelta(seconds=settings.execution_timeout_seconds + 5)
    # The install before the call has 60 seconds of its own, when installs are on.
    monkeypatch.setattr(settings, "allow_driver_pip_install", what == "too short for an install")

    async def load(*_args):
        async with lab.sessions() as db:
            lease = await db.get(ConfigureLease, device_id)
            if what == "taken over":
                lease.holder = uuid.uuid4()
            else:
                left = {"too short": -1, "too short for an install": 59}.get(what, 1000)
                lease.held_until = datetime.now(timezone.utc) + spare + timedelta(seconds=left)
            await db.commit()
        return "/tmp/driver"

    monkeypatch.setattr(ex_service, "load_driver", load)
    if what == "a wait for a thread":
        real = asyncio.to_thread

        async def late(call, *args, **kwargs):
            if "driver_path" in kwargs:  # not a judgment of the configuration
                past = datetime.now(timezone.utc) + timedelta(seconds=1001)
                monkeypatch.setattr(configure_lease, "_utc_now", lambda: past)
            return await real(call, *args, **kwargs)

        monkeypatch.setattr(ex_service.asyncio, "to_thread", late)
    run = (await _send(lab)).json()
    assert (run["status"], run["error"]) == (
        "FAILED",
        "not sent to the device: preparing the driver took too long; apply the configuration again",
    )
    assert run["completed_at"] is not None
    assert lab.driver.calls == []


async def test_a_lease_covers_the_whole_bound_of_a_run(lab, monkeypatch):
    monkeypatch.setattr(settings, "execution_timeout_seconds", 600)
    lab.driver.held = True
    before = datetime.now(timezone.utc)
    request = asyncio.create_task(_send(lab))
    assert await asyncio.to_thread(lab.driver.started.wait, 30)
    [lease] = await _rows(lab, ConfigureLease)
    held_until = lease.held_until.replace(tzinfo=timezone.utc)
    assert held_until >= before + timedelta(seconds=configure_run_bound_seconds(600))
    lab.driver.go_on.set()
    await request


def test_the_preparation_allowance_covers_its_parts():
    """Two installs, because a failed one before the schema read can be tried again before
    the call, and `latest_start` keeps room for that one."""
    parts = (
        driver_loader.DRIVER_DOWNLOAD_DEADLINE_SECONDS
        + settings.status_check_timeout_seconds
        + 2 * driver_sandbox.DRIVER_PIP_INSTALL_TIMEOUT_SECONDS
        + configure_lease._CHILD_ALLOWANCE.total_seconds()
    )
    assert parts <= CONFIGURE_PREPARATION_SECONDS


@pytest.mark.parametrize("dry_run", [False, True])
async def test_a_send_past_its_start_by_starts_nothing(lab, dry_run):
    late = datetime.now(timezone.utc) - timedelta(seconds=1)
    resp = await _send(lab, start_by=late.isoformat(), dry_run=dry_run)
    assert (resp.status_code, resp.json()["detail"]["error"]) == (409, "configure_sent_too_late")
    assert (await _rows(lab, ExecutionRun), await _rows(lab, ConfigureLease)) == ([], [])
    assert lab.driver.calls == []


@pytest.mark.parametrize("reads_in_time", [1, 2])
async def test_a_process_that_stopped_before_its_driver_call_starts_nothing(
    lab, monkeypatch, reads_in_time
):
    """The process stops for 400 seconds: the job may be cancelled, or sent by another
    process, since. Stopped before the clock read that takes the device, the send is too
    late; stopped right after it, the lease that read gave is spent."""
    now = datetime.now(timezone.utc)
    reads = iter([now] * reads_in_time)
    monkeypatch.setattr(
        configure_lease, "_utc_now", lambda: next(reads, now + timedelta(seconds=400))
    )
    resp = await _send(lab, start_by=(now + timedelta(seconds=60)).isoformat())
    if reads_in_time == 1:
        assert resp.status_code == 409
        assert resp.json()["detail"]["error"] == "configure_sent_too_late"
        assert await _rows(lab, ExecutionRun) == []
    else:
        assert resp.json()["error"] == configure_lease.CONFIGURE_LEASE_SPENT_ERROR
    assert await _rows(lab, ConfigureLease) == []
    assert lab.driver.calls == []


async def test_a_run_is_written_and_found_under_the_id_its_sender_chose(lab):
    run_id = str(uuid.uuid4())
    in_time = datetime.now(timezone.utc) + timedelta(minutes=1)
    assert (await lab.get(f"/runs/{run_id}/internal", headers=TOKEN)).status_code == 404
    sent = await _send(lab, run_id=run_id, start_by=in_time.isoformat())
    assert sent.json()["id"] == run_id
    found = await lab.get(f"/runs/{run_id}/internal", headers=TOKEN)
    assert found.status_code == 200
    answered = {key: sent.json()[key] for key in ("id", "status", "error", "started_at")}
    answered["started_at"] = answered["started_at"].removesuffix("Z")  # SQLite drops the zone
    assert found.json() == answered


async def test_the_outcome_read_needs_the_internal_token(lab):
    run_id = (await _send(lab)).json()["id"]
    for headers in ({}, {"X-Internal-Token": "wrong"}, {"Authorization": "Bearer x"}):
        assert (await lab.get(f"/runs/{run_id}/internal", headers=headers)).status_code == 403


async def test_a_manual_execute_names_no_run_id(lab):
    """Only a service may choose a run's id or its last moment; the user route has neither."""
    run_id = str(uuid.uuid4())
    late = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    run = (await _send(lab, "/execute", run_id=run_id, start_by=late)).json()
    assert (run["status"], run["id"] != run_id) == ("SUCCESS", True)
