"""A due apply job whose fire-time check is not answered is kept and tried again (issue
#2254, CFG-SCHED-5, CFG-SCHED-6, CFG-SCHED-11).

Invariant: at its due time a job is fired, or refused for a reason a service gave, or
kept for a later tick, within a bound; "nobody answered" is never recorded as "not
authorized" or "not active". And the applies of one device are sent in the order they
were due, whichever of them is answered first (CFG-SCHED-2;
`test_apply_job_put_back_live_pg.py` enumerates it on PostgreSQL).

A second invariant (CFG-AUTH-7): a job is fired only for a creator whose account auth says
is active. Not active is a no; not said is not known.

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


def _down(_request):
    return httpx.ConnectError("down")


def _account(active: bool) -> httpx.Response:
    """Auth's answer about an account: its groups, or the 404 of one that is inactive or
    that it does not know."""
    return _json([]) if active else _json({"detail": "User not found"}, 404)


class Lab:
    """The fake clock, the faked peers, and the jobs' database."""

    def __init__(self, sessions, monkeypatch):
        self.sessions = sessions
        self.now = START
        self.executed: list[str] = []
        self.sent: list[tuple[float, uuid.UUID]] = []  # seconds after START, and the job
        self.job_of_version: dict[str, uuid.UUID] = {}
        self.requests: Counter = Counter()
        # Per peer read: a bool (the flag it answers), or a callable giving a response
        # or an exception, called with the request.
        self.account = self.acl = self.owner = self.status = True
        self.execute = lambda _request: _json(
            {"id": str(uuid.uuid4()), "status": "SUCCESS"}, status=201
        )
        # What execution says of a run asked for by its id: no such run.
        self.run = lambda _request: _json({"detail": "Execution run not found"}, status=404)
        monkeypatch.setattr(apply_scheduler, "_utc_now", lambda: self.now)
        monkeypatch.setattr(settings, "internal_api_token", "test-token")
        monkeypatch.setattr(settings, "apply_scheduler_interval_seconds", INTERVAL)
        monkeypatch.setattr(settings, "apply_job_check_retry_seconds", BOUND)
        monkeypatch.setattr(settings, "auth_service_url", "http://auth")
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
        if host == "execution" and request.method == "GET":
            answer = self.run(request)
        elif host == "execution":
            body = json.loads(request.content)
            self.executed.append(body["device_id"])
            sent_at = (self.now - START).total_seconds()
            self.sent.append((sent_at, self.job_of_version[body["config_version_id"]]))
            answer = self.execute(request)
        elif host == "auth":
            assert (request.method, path.rsplit("/", 1)[1]) == ("GET", "groups")
            self.requests["account"] += 1
            answer = self.account
            answer = _account(answer) if isinstance(answer, bool) else answer(request)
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

    async def job(
        self,
        *,
        due: datetime = START,
        reservation: bool = False,
        device_id: uuid.UUID | None = None,
        version_number: int = 1,
        **values,
    ) -> uuid.UUID:
        async with self.sessions() as db:
            version = DeviceConfigVersion(
                device_id=device_id or uuid.uuid4(),
                version_number=version_number,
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
                **values,
            )
            db.add(job)
            await db.commit()
            self.job_of_version[str(version.id)] = job.id
            return job.id

    async def two_applies(
        self, *, apart: int, first_due: datetime = START, first_created_by=None, **later
    ) -> tuple:
        """Two versions of one device, the second due `apart` seconds after the first."""
        device_id = uuid.uuid4()
        first = await self.job(device_id=device_id, due=first_due, created_by=first_created_by)
        due = first_due + timedelta(seconds=apart)
        second = await self.job(device_id=device_id, due=due, version_number=2, **later)
        return first, second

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
    "the creator's account": (
        "account",
        {},
        False,
        (CREATOR_UNAUTHORIZED_ERROR, CREATOR_UNCHECKED_ERROR),
    ),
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
        "could not check in time whether the reservation is active",
        "could not check in time whether the creator is authorized for this device",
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
@pytest.mark.parametrize("tied", [False, True], ids=["untied", "tied"])
@pytest.mark.parametrize("owner", [True, False, _down], ids=["owner", "no owner", "owner out"])
@pytest.mark.parametrize("acl", [True, False, _down], ids=["grant", "no grant", "acl out"])
async def test_an_account_that_is_not_active_has_no_authority_at_the_due_time(
    lab, acl, owner, tied
):
    """Skipped at its first tick with the reason of any other no, over every answer of acl
    and reservations."""
    lab.account, lab.acl, lab.owner = False, acl, owner
    job_id = await lab.job(reservation=tied)
    await lab.ticks(1)
    assert await lab.outcome(job_id) == ("skipped", CREATOR_UNAUTHORIZED_ERROR, START)
    assert lab.executed == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tied", [False, True], ids=["untied", "tied"])
@pytest.mark.parametrize("owner", [True, False, _down], ids=["owner", "no owner", "owner out"])
@pytest.mark.parametrize("acl", [True, False, _down], ids=["grant", "no grant", "acl out"])
async def test_an_active_accounts_job_follows_its_grant_and_its_reservation(lab, acl, owner, tied):
    """A yes from either fires it, a no from both skips it, anything else keeps it."""
    lab.acl, lab.owner = acl, owner
    job_id = await lab.job(reservation=tied)
    await lab.ticks(1)
    if True in (acl, owner):
        expected = ("success", None, START)
    elif (acl, owner) == (False, False):
        expected = ("skipped", CREATOR_UNAUTHORIZED_ERROR, START)
    else:
        expected = ("pending", None, None)
    assert await lab.outcome(job_id) == expected
    assert len(lab.executed) == (expected[0] == "success")


@pytest.mark.asyncio
@pytest.mark.parametrize("active", [True, False], ids=["active", "not active"])
async def test_the_state_of_the_account_when_auth_answers_again_decides_a_kept_job(lab, active):
    """While auth does not answer the job is kept and nobody else is asked; the state the
    account has at the first try that is answered decides, whatever it was before."""
    job_id, _, (refused, _) = await _waiting_job(lab, "the creator's account")
    await lab.ticks(3)
    assert await lab.outcome(job_id) == ("pending", None, None)
    assert (lab.requests["acl"], lab.requests["owner"]) == (0, 0)
    lab.account = active
    answered_at = lab.now
    await lab.ticks(2)
    fired, skipped = ("success", None, answered_at), ("skipped", refused, answered_at)
    assert await lab.outcome(job_id) == (fired if active else skipped)
    assert len(lab.executed) == active


@pytest.mark.asyncio
async def test_each_creators_own_account_decides_their_job(lab):
    """Two jobs in one tick: the account asked about is the job's creator's."""
    present, gone = uuid.uuid4(), uuid.uuid4()
    lab.account = lambda request: _account(str(present) in request.url.path)
    theirs, other = await lab.job(created_by=present), await lab.job(created_by=gone)
    await lab.ticks(1)
    assert (await lab.outcome(theirs))[0] == "success"
    assert await lab.outcome(other) == ("skipped", CREATOR_UNAUTHORIZED_ERROR, START)
    assert lab.sent == [(0, theirs)]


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
async def test_a_later_apply_first_tried_when_acl_is_back_waits_for_the_earlier(lab):
    """The second apply comes due with the peers back up. Untried jobs go first in a tick,
    so without its turn it would be sent before the one that waited."""
    lab.acl, lab.owner = _down, False
    first, second = await lab.two_applies(apart=300)
    await lab.ticks(10)
    assert (lab.now, lab.sent) == (START + timedelta(seconds=300), [])
    lab.acl = True
    await lab.ticks(3)
    assert lab.sent == [(300, first), (330, second)]


@pytest.mark.asyncio
async def test_a_later_apply_whose_own_check_is_answered_waits_for_the_earlier(lab):
    """The second creator owns a reservation, so their check needs no acl; the first
    creator holds a grant, and acl is out."""
    owner = uuid.uuid4()
    lab.acl = _down
    lab.owner = lambda request: _json({"owns_active": request.url.params["user_id"] == str(owner)})
    first, second = await lab.two_applies(apart=120, created_by=owner)
    await lab.ticks(14)
    assert lab.sent == []
    # It was never claimed: waiting for its turn is not an unanswered try.
    async with lab.sessions() as db:
        waits = await db.get(DeviceConfigApplyJob, second)
        assert (waits.status, waits.claimed_at) == ("pending", None)
        assert (waits.check_unanswered_since, waits.check_unanswered_at) == (None, None)
    lab.acl = True
    await lab.ticks(3)
    assert lab.sent == [(420, first), (450, second)]


@pytest.mark.asyncio
async def test_one_missed_answer_does_not_turn_two_applies_of_one_tick_around(lab):
    """Both are listed in one tick, and acl misses only the first request: the second is
    not claimed behind an apply that was just put back."""
    answers = iter([httpx.ConnectError("down")])
    lab.acl, lab.owner = lambda _request: next(answers, _json({"allowed": True})), False
    first, second = await lab.two_applies(apart=15, first_due=START - timedelta(seconds=20))
    await lab.ticks(4)
    assert lab.sent == [(30, first), (60, second)]


@pytest.mark.asyncio
async def test_two_applies_of_one_device_due_in_one_tick_both_fire_in_it(lab):
    """Nothing waits when every check is answered."""
    first, second = await lab.two_applies(apart=15, first_due=START - timedelta(seconds=20))
    await lab.ticks(1)
    assert lab.sent == [(0, first), (0, second)]


@pytest.mark.asyncio
async def test_an_apply_behind_one_that_ends_at_its_bound_has_its_own_wait(lab):
    """The later apply is tried once the earlier one ended without an answer, and is then
    kept for the whole bound from its own first unanswered try."""
    lab.acl, lab.owner = _down, False
    first, second = await lab.two_applies(apart=INTERVAL)
    await lab.ticks(BOUND // INTERVAL + 1)
    ended = START + timedelta(seconds=BOUND)
    assert await lab.outcome(first) == ("skipped", CREATOR_UNCHECKED_ERROR, ended)
    await lab.ticks(BOUND // INTERVAL)
    assert await lab.outcome(second) == ("pending", None, None)
    await lab.ticks(1)
    ended += timedelta(seconds=INTERVAL + BOUND)
    assert await lab.outcome(second) == ("skipped", CREATOR_UNCHECKED_ERROR, ended)
    assert lab.sent == []


@pytest.mark.asyncio
async def test_applies_that_wait_their_turn_leave_the_places_of_a_tick(lab):
    """Twelve applies behind one that waits: a job of another device, due after them all,
    is tried at its first tick."""
    device_id, checkable = uuid.uuid4(), uuid.uuid4()
    lab.acl = _down
    lab.owner = lambda request: _json(
        {"owns_active": request.url.params["user_id"] == str(checkable)}
    )
    await lab.job(device_id=device_id)
    await lab.ticks(1)
    for n in range(12):
        due = START + timedelta(seconds=n)
        await lab.job(device_id=device_id, due=due, version_number=n + 2)
    other = await lab.job(due=lab.now, created_by=checkable)
    await lab.ticks(1)
    assert lab.sent == [(30, other)]


@pytest.mark.asyncio
async def test_applies_behind_an_untried_one_leave_a_place_to_another_device(lab):
    """Ten untried applies of one device, the first of them not answered, and a job of
    another device due after them all: it is sent in the same tick. The nine behind the
    first could only have been refused by the claim."""
    device_id, checkable = uuid.uuid4(), uuid.uuid4()
    lab.acl = _down
    lab.owner = lambda request: _json(
        {"owns_active": request.url.params["user_id"] == str(checkable)}
    )
    queue = [
        await lab.job(
            device_id=device_id, due=START - timedelta(seconds=60 - n), version_number=n + 1
        )
        for n in range(10)
    ]
    other = await lab.job(created_by=checkable)
    await lab.ticks(1)
    assert lab.sent == [(0, other)]
    assert [(await lab.outcome(job_id))[0] for job_id in queue] == ["pending"] * 10


@pytest.mark.asyncio
async def test_applies_behind_one_whose_claim_always_raises_leave_a_place_to_a_waiting_job(
    lab, monkeypatch
):
    """The first of ten applies of one device can never be claimed, so it stays untried and
    the nine behind it can never go. Another device's job, put back once, is tried at the
    next tick all the same."""
    lab.acl, lab.owner = _down, False
    waiting = await lab.job()
    await lab.ticks(1)
    assert lab.sent == []
    device_id = uuid.uuid4()
    queue = [
        await lab.job(
            device_id=device_id, due=START - timedelta(seconds=60 - n), version_number=n + 1
        )
        for n in range(10)
    ]
    real = apply_scheduler.fire_job

    async def fire(db, job, client, *, claimed_at):
        if job.id == queue[0]:
            raise RuntimeError("the claim failed")
        await real(db, job, client, claimed_at=claimed_at)

    monkeypatch.setattr(apply_scheduler, "fire_job", fire)
    lab.acl = True
    await lab.ticks(2)
    assert lab.sent == [(30, waiting)]
    assert [(await lab.outcome(job_id))[0] for job_id in queue] == ["pending"] * 10


@pytest.mark.asyncio
@pytest.mark.parametrize("others,second_at", [(8, 30), (9, 60)])
async def test_the_second_apply_of_a_device_slips_a_tick_when_jobs_in_turn_fill_it(
    lab, others, second_at
):
    """The cost of listing the jobs behind an earlier apply last: with nine waiting jobs of
    other devices the tick has no place for the second apply, which goes at the next."""
    owner = uuid.uuid4()
    lab.acl = _down
    lab.owner = lambda request: _json({"owns_active": request.url.params["user_id"] == str(owner)})
    for _ in range(others):
        await lab.job()
    await lab.ticks(1)
    first, second = await lab.two_applies(
        apart=15, first_due=START, first_created_by=owner, created_by=owner
    )
    await lab.ticks(2)
    assert lab.sent == [(30, first), (second_at, second)]


@pytest.mark.asyncio
@pytest.mark.parametrize("dry", ["the earlier", "the later"])
async def test_a_dry_run_has_no_turn_to_wait_for_or_to_give(lab, dry):
    """It sends nothing to the device: the later of the two is sent while the earlier one
    waits for its answer."""
    owner, device_id = uuid.uuid4(), uuid.uuid4()
    lab.acl = _down
    lab.owner = lambda request: _json({"owns_active": request.url.params["user_id"] == str(owner)})
    first = await lab.job(
        device_id=device_id, dry_run=dry == "the earlier", due=START - timedelta(seconds=5)
    )
    second = await lab.job(
        device_id=device_id, dry_run=dry == "the later", version_number=2, created_by=owner
    )
    await lab.ticks(1)
    assert lab.sent == [(0, second)]
    assert (await lab.outcome(first))[0] == "pending"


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
    """The call may have reached the device, so only the checks before it are tried again: a
    job that waited and then lost its execute call is not sent twice. It is `running` while
    its run is, and then ends as the run did (issue #2296, CFG-STATE-10)."""
    job_id, peer, _ = await _waiting_job(lab, "the creator's grant")
    await lab.ticks(1)
    setattr(lab, peer, True)
    lab.execute = lambda _request: httpx.ReadTimeout("slow")
    lab.run = lambda _request: _json({"status": "RUNNING"})
    await lab.ticks(3)
    assert await lab.outcome(job_id) == ("running", None, None)
    lab.run = lambda _request: _json({"status": "FAILED", "error": "driver raised OSError"})
    await lab.ticks(1)
    status, error, _ = await lab.outcome(job_id)
    assert (status, error) == ("failed", "driver raised OSError")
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
