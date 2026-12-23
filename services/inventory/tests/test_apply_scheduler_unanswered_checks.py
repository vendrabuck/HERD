"""A due apply job whose fire-time check is not answered is kept and tried again (issue
#2254, CFG-SCHED-5, CFG-SCHED-6, CFG-SCHED-11).

Invariant: at its due time a job is fired, or refused for a reason a service gave, or
kept for a later tick, within a bound; "nobody answered" is never recorded as "not
authorized" or "not active".

Every test drives the real loop (`run_scheduler_loop`) on a fake clock: the loop's sleep
moves the clock on by the seconds it was asked to wait and ends the run after the ticks
asked for. The peers are faked at the HTTP transport, so the scheduler's own requests and
the shared helper's (`herd_common.acl`) are the real ones.
"""

import asyncio
import contextlib
import json
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from app.config import Settings, settings
from app.database import Base
from app.models.device_config_apply_job import DeviceConfigApplyJob
from app.models.device_config_version import DeviceConfigVersion
from app.routers.apply_jobs import cancel_apply_job
from app.schemas.device_config import ApplyJobResponse
from app.services import apply_scheduler
from app.services.apply_scheduler import (
    CREATOR_UNAUTHORIZED_ERROR,
    CREATOR_UNCHECKED_ERROR,
    RESERVATION_INACTIVE_ERROR,
    RESERVATION_UNCHECKED_ERROR,
)
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

START = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)
INTERVAL = 30
BOUND = 600


def _json(body, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=body)


# Each way a peer fails to answer: what its transport gives back or raises.
UNANSWERED = {
    "connection refused": lambda: httpx.ConnectError("down"),
    "timeout": lambda: httpx.ReadTimeout("slow"),
    "500": lambda: _json({"detail": "boom"}, 500),
    "503": lambda: _json({"detail": "groups"}, 503),
    "403 naming yes": lambda: _json({"allowed": True, "owns_active": True, "is_active": True}, 403),
    "not json": lambda: httpx.Response(200, content=b"<p>no</p>"),
    "flag missing": lambda: _json({}),
    "flag not a boolean": lambda: _json({k: "true" for k in ("allowed", "owns_active")}),
}


class Lab:
    """The fake clock, the faked peers, and the jobs' database."""

    def __init__(self, sessions, monkeypatch):
        self.sessions = sessions
        self.now = START
        self.executed: list[str] = []
        self.requests: Counter = Counter()
        # Per peer read: a bool (the flag it answers), or a callable giving a response
        # or an exception, called with the request.
        self.acl = self.owner = self.status = True
        self.execute = lambda _request: _json(
            {"id": str(uuid.uuid4()), "status": "SUCCESS"}, status=201
        )
        monkeypatch.setattr(apply_scheduler, "_utc_now", lambda: self.now)
        monkeypatch.setattr(settings, "internal_api_token", "test-token")
        monkeypatch.setattr(settings, "apply_scheduler_interval_seconds", INTERVAL)
        monkeypatch.setattr(settings, "apply_job_check_retry_seconds", BOUND)
        monkeypatch.setattr(settings, "acl_service_url", "http://acl")
        monkeypatch.setattr(settings, "reservations_service_url", "http://reservations")
        monkeypatch.setattr(settings, "execution_service_url", "http://execution")
        real_client = httpx.AsyncClient
        transport = httpx.MockTransport(self._answer)
        monkeypatch.setattr(httpx, "AsyncClient", lambda: real_client(transport=transport))
        self._monkeypatch = monkeypatch

    def _answer(self, request: httpx.Request) -> httpx.Response:
        host, path = request.url.host, request.url.path
        assert request.headers["x-internal-token"] == "test-token"
        if host == "execution":
            self.executed.append(json.loads(request.content)["device_id"])
            answer = self.execute(request)
        else:
            name, key = {
                ("acl", "/internal/check"): ("acl", "allowed"),
                ("reservations", "/internal/active"): ("owner", "owns_active"),
            }.get((host, path), ("status", "is_active"))
            self.requests[name] += 1
            answer = getattr(self, name)
            answer = _json({key: answer}) if isinstance(answer, bool) else answer(request)
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def job(self, *, due: datetime = START, reservation: bool = False, **values) -> uuid.UUID:
        async with self.sessions() as db:
            version = DeviceConfigVersion(
                device_id=uuid.uuid4(),
                version_number=1,
                connection_type="Management",
                config={"vlan": 100},
                created_by=uuid.uuid4(),
            )
            db.add(version)
            await db.flush()
            job = DeviceConfigApplyJob(
                device_id=version.device_id,
                version_id=version.id,
                scheduled_for=due,
                reservation_id=uuid.uuid4() if reservation else None,
                status="pending",
                created_by=values.pop("created_by", None) or uuid.uuid4(),
            )
            db.add(job)
            await db.commit()
            return job.id

    async def ticks(self, count: int) -> None:
        """Run `count` ticks of the real loop, each followed by its real wait."""
        left = count

        async def sleep(seconds):
            nonlocal left
            self.now += timedelta(seconds=seconds)
            left -= 1
            if left == 0:
                raise asyncio.CancelledError

        with self._monkeypatch.context() as patched, contextlib.suppress(asyncio.CancelledError):
            patched.setattr(apply_scheduler.asyncio, "sleep", sleep)
            await apply_scheduler.run_scheduler_loop(self.sessions)

    async def row(self, job_id) -> ApplyJobResponse:
        """The job as the API answers it."""
        async with self.sessions() as db:
            return ApplyJobResponse.model_validate(await db.get(DeviceConfigApplyJob, job_id))

    async def outcome(self, job_id) -> tuple:
        job = await self.row(job_id)
        fired_at = job.fired_at and job.fired_at.replace(tzinfo=timezone.utc)
        return job.status, job.error, fired_at


@pytest.fixture
async def lab(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield Lab(async_sessionmaker(engine, expire_on_commit=False), monkeypatch)
    await engine.dispose()


# Each check a job depends on: the peer read that decides it, what the other reads say,
# whether the job names a reservation, and the reasons for "no" and for "not answered".
CHECKS = {
    "the creator's grant": (
        "acl",
        {"owner": False},
        False,
        (CREATOR_UNAUTHORIZED_ERROR, CREATOR_UNCHECKED_ERROR),
    ),
    "the creator's reservation": (
        "owner",
        {"acl": False},
        False,
        (CREATOR_UNAUTHORIZED_ERROR, CREATOR_UNCHECKED_ERROR),
    ),
    "the job's reservation": (
        "status",
        {},
        True,
        (RESERVATION_INACTIVE_ERROR, RESERVATION_UNCHECKED_ERROR),
    ),
}


async def _waiting_job(lab, check, failure="connection refused", **values):
    peer, others, tied, reasons = CHECKS[check]
    for name, answer in others.items():
        setattr(lab, name, answer)
    setattr(lab, peer, lambda _request: UNANSWERED[failure]())
    return await lab.job(reservation=tied, **values), peer, reasons


def test_the_reasons_are_fixed_and_say_what_was_established():
    assert (RESERVATION_INACTIVE_ERROR, CREATOR_UNAUTHORIZED_ERROR) == (
        "reservation not currently active",
        "creator no longer authorized for this device",
    )
    assert (RESERVATION_UNCHECKED_ERROR, CREATOR_UNCHECKED_ERROR) == (
        "could not check in time whether the reservation is active; nothing was applied",
        "could not check in time whether the creator is authorized for this device; "
        "nothing was applied",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", list(UNANSWERED))
@pytest.mark.parametrize("check", list(CHECKS))
async def test_a_job_whose_check_is_not_answered_waits_and_then_fires_once(lab, check, failure):
    """Three ticks without an answer, then a yes: the job fires at the fourth tick, once,
    and its record shows when it was due and when it ran."""
    job_id, peer, _ = await _waiting_job(lab, check, failure)

    for _ in range(3):
        await lab.ticks(1)
        assert await lab.outcome(job_id) == ("pending", None, None)
    assert lab.executed == []
    assert lab.requests[peer] == 3

    setattr(lab, peer, True)
    answered_at = lab.now
    await lab.ticks(3)

    assert await lab.outcome(job_id) == ("success", None, answered_at)
    assert len(lab.executed) == 1
    job = await lab.row(job_id)
    assert job.scheduled_for.replace(tzinfo=timezone.utc) == START
    assert answered_at == START + timedelta(seconds=3 * INTERVAL)


@pytest.mark.asyncio
@pytest.mark.parametrize("check", list(CHECKS))
async def test_a_no_after_the_wait_skips_the_job_with_the_reason_the_service_gave(lab, check):
    """The later try asks again: standing lost, or a reservation ended, during the wait."""
    job_id, peer, (refused, _) = await _waiting_job(lab, check)
    await lab.ticks(3)

    setattr(lab, peer, False)
    answered_at = lab.now
    await lab.ticks(2)

    assert await lab.outcome(job_id) == ("skipped", refused, answered_at)
    assert lab.executed == []


@pytest.mark.asyncio
@pytest.mark.parametrize("due", [START, START - timedelta(hours=2)], ids=["on time", "late"])
@pytest.mark.parametrize("check", list(CHECKS))
async def test_a_check_not_answered_within_the_bound_ends_the_job_with_that_reason(lab, check, due):
    """The bound counts from the first unanswered try, so a job first tried late (after an
    outage of the scheduler itself) is kept as long as one tried on time."""
    job_id, peer, (_, unchecked) = await _waiting_job(lab, check, due=due)

    await lab.ticks(BOUND // INTERVAL)
    assert await lab.outcome(job_id) == ("pending", None, None)
    assert lab.now == START + timedelta(seconds=BOUND)
    await lab.ticks(1)
    ended = ("skipped", unchecked, START + timedelta(seconds=BOUND))
    assert await lab.outcome(job_id) == ended

    # It is over: an answer that comes later does not bring it back.
    setattr(lab, peer, True)
    await lab.ticks(2)
    assert await lab.outcome(job_id) == ended
    assert lab.executed == []


@pytest.mark.asyncio
async def test_a_yes_after_the_bound_still_fires_the_job(lab):
    """An answer always decides; the bound only ends a job that still has none. Here the
    scheduler itself was down past the bound."""
    job_id, peer, _ = await _waiting_job(lab, "the creator's grant")
    await lab.ticks(1)
    lab.now += timedelta(seconds=2 * BOUND)
    lab.acl = True
    answered_at = lab.now
    await lab.ticks(1)
    assert await lab.outcome(job_id) == ("success", None, answered_at)


@pytest.mark.asyncio
@pytest.mark.parametrize("check", list(CHECKS))
async def test_a_bound_of_zero_keeps_no_job(lab, monkeypatch, check):
    monkeypatch.setattr(settings, "apply_job_check_retry_seconds", 0)
    job_id, _, (_, unchecked) = await _waiting_job(lab, check)
    await lab.ticks(1)
    assert await lab.outcome(job_id) == ("skipped", unchecked, START)


@pytest.mark.asyncio
@pytest.mark.parametrize("check", list(CHECKS))
async def test_a_no_at_the_first_tick_skips_the_job_at_once(lab, check):
    job_id, peer, (refused, _) = await _waiting_job(lab, check)
    setattr(lab, peer, False)
    await lab.ticks(1)
    assert await lab.outcome(job_id) == ("skipped", refused, START)
    assert lab.executed == []


@pytest.mark.asyncio
async def test_a_reservation_that_does_not_exist_is_a_no(lab):
    job_id = await lab.job(reservation=True)
    lab.status = lambda _request: _json({"detail": "Reservation not found"}, 404)
    await lab.ticks(1)
    assert await lab.outcome(job_id) == ("skipped", RESERVATION_INACTIVE_ERROR, START)


@pytest.mark.asyncio
@pytest.mark.parametrize("down", ["acl", "owner"])
async def test_a_yes_from_one_service_fires_the_job_while_the_other_is_out(lab, down):
    job_id = await lab.job()
    setattr(lab, down, lambda _request: httpx.ConnectError("down"))
    await lab.ticks(1)
    assert await lab.outcome(job_id) == ("success", None, START)


@pytest.mark.asyncio
async def test_without_an_internal_token_nobody_is_asked_and_the_job_waits(lab, monkeypatch):
    monkeypatch.setattr(settings, "internal_api_token", "")
    tied, untied = await lab.job(reservation=True), await lab.job()
    await lab.ticks(1)
    for job_id in (tied, untied):
        assert await lab.outcome(job_id) == ("pending", None, None)
    assert (lab.requests, lab.executed) == (Counter(), [])


@pytest.mark.asyncio
async def test_waiting_jobs_take_turns_and_never_hold_up_one_that_can_be_checked(lab):
    """25 jobs that cannot be checked, all due before one that can: a tick takes ten, and
    the checkable one fires at the third. Every waiting job is then tried within three
    ticks."""
    checkable = uuid.uuid4()
    asked: list[str] = []

    def acl(request):
        user = json.loads(request.content)["user_id"]
        asked.append(user)
        return _json({"allowed": True}) if user == str(checkable) else httpx.ConnectError("down")

    lab.acl, lab.owner = acl, False
    for n in range(25):
        await lab.job(due=START - timedelta(minutes=30 - n))
    job_id = await lab.job(due=START, created_by=checkable)

    await lab.ticks(3)
    assert (await lab.outcome(job_id))[0] == "success"
    assert len(set(asked[:26])) == 26, "a waiting job was tried again before a job never tried"
    # A job that comes due during the outage goes before all that wait.
    new_job = await lab.job(due=lab.now, created_by=checkable)
    await lab.ticks(1)
    assert (await lab.outcome(new_job))[0] == "success"
    for _ in range(3):
        asked.clear()
        await lab.ticks(3)
        assert len(set(asked)) == 25, "three ticks did not reach every waiting job"


@pytest.mark.asyncio
async def test_a_waiting_job_can_be_cancelled_and_then_never_fires(lab):
    job_id, peer, _ = await _waiting_job(lab, "the creator's grant")
    await lab.ticks(1)
    async with lab.sessions() as db:
        await cancel_apply_job(job_id, payload={"sub": "a", "role": "admin"}, db=db)
    setattr(lab, peer, True)
    await lab.ticks(2)
    assert await lab.outcome(job_id) == ("cancelled", None, None)
    assert lab.executed == []


@pytest.mark.asyncio
async def test_an_apply_execution_did_not_answer_is_never_repeated(lab):
    """The call may have reached the device, so only the checks before it are tried again:
    a job that waited and then lost its execute call fails, once."""
    job_id, peer, _ = await _waiting_job(lab, "the creator's grant")
    await lab.ticks(1)
    setattr(lab, peer, True)
    lab.execute = lambda _request: httpx.ReadTimeout("slow")
    await lab.ticks(3)
    status, error, _ = await lab.outcome(job_id)
    assert (status, error) == ("failed", "execution service unreachable (ReadTimeout)")
    assert len(lab.executed) == 1


@pytest.mark.parametrize("value", ["-1", "86401", "1.5", "ten", ""])
def test_a_wait_outside_its_range_is_refused(monkeypatch, value):
    monkeypatch.setenv("APPLY_JOB_CHECK_RETRY_SECONDS", value)
    with pytest.raises(ValidationError) as refused:
        Settings(_env_file=None)
    assert [e["loc"] for e in refused.value.errors()] == [("apply_job_check_retry_seconds",)]


@pytest.mark.parametrize("value,loaded", [("0", 0), ("86400", 86400), (None, 600)])
def test_a_wait_inside_its_range_is_taken(monkeypatch, value, loaded):
    monkeypatch.delenv("APPLY_JOB_CHECK_RETRY_SECONDS", raising=False)
    if value is not None:
        monkeypatch.setenv("APPLY_JOB_CHECK_RETRY_SECONDS", value)
    assert Settings(_env_file=None).apply_job_check_retry_seconds == loaded
