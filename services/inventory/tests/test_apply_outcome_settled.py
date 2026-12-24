"""A scheduled apply is recorded as its run ended, and a device never runs two (issues
#2296 and #2301; CFG-STATE-5, CFG-STATE-7, CFG-STATE-8, CFG-STATE-10, CFG-SCHED-8).

Invariant: whatever becomes of the answer to a send, the job ends as its run did, the
configuration is sent once per run, and the device's next apply is sent only after the
run has ended.

Every test drives the real loop (`run_scheduler_loop`) on a fake clock. `Execution` is a
model of the service at the HTTP transport, with the contract inventory relies on: one
configure per device (CFG-EXEC-22), no start after `start_by` (CFG-EXEC-23), and a run
that can be asked for by the id the sender chose (CFG-RUN-12). A run takes as long as its
configuration says; a send whose answer comes later than the client's read timeout moves
the clock on by that timeout and raises `ReadTimeout`, as the socket would.
"""

import asyncio
import contextlib
import json
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from app.config import settings
from app.database import Base
from app.models.device import Device, DeviceStatus
from app.models.device_config_apply_job import DeviceConfigApplyJob
from app.models.device_config_version import DeviceConfigVersion
from app.models.template import DeviceTemplate
from app.routers.device_configs import apply_config_version
from app.services import apply_outcome, apply_scheduler
from herd_common.configure_runs import configure_run_bound_seconds
from herd_common.enums import TopologyType
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

START = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)
INTERVAL = 30


class Execution:
    def __init__(self, lab):
        self.lab = lab
        self.runs: dict[str, dict] = {}
        self.sends: list[tuple[str, float]] = []  # the configuration's name, and when
        self.lose_the_answer = None  # an exception, or a status, in place of the answer
        self.lose_the_answer_of: str | None = None  # one configuration's name
        self.ahead = timedelta(0)  # of its clock, before inventory's
        self.lose_the_request = False
        self.answers_reads = True
        self.busy_until: datetime | None = None  # held by a configure HERD did not schedule

    def state(self, run) -> dict:
        done = run["ends"] is not None and run["ends"] <= self.lab.now
        return {
            "id": run["id"],
            "status": run["result"] if done else "RUNNING",
            "error": run["error"] if done else None,
            "started_at": (run["starts"] + self.ahead).isoformat(),
        }

    def answer(self, request: httpx.Request) -> httpx.Response:
        if request.url.path != "/execute":  # the immediate apply's, under its caller's token
            assert request.headers["x-internal-token"] == "test-token"
        if request.method == "GET":
            if not self.answers_reads:
                raise httpx.ConnectError("down")
            run = self.runs.get(request.url.path.split("/")[2])
            return httpx.Response(200, json=self.state(run)) if run else httpx.Response(404)
        body = json.loads(request.content)
        config, now = body["method_kwargs"], self.lab.now
        self.sends.append((config["name"], (now - START).total_seconds()))
        if self.lose_the_request:
            raise httpx.RemoteProtocolError("dropped")
        if "start_by" in body and now + self.ahead > datetime.fromisoformat(body["start_by"]):
            return httpx.Response(409, json={"detail": {"error": "configure_sent_too_late"}})
        lease = timedelta(seconds=configure_run_bound_seconds(settings.execution_timeout_seconds))
        if any(now < (r["ends"] or r["starts"] + lease) for r in self.runs.values()) or (
            self.busy_until and now < self.busy_until
        ):
            detail = {"error": "device_configure_in_progress", "message": "Busy."}
            return httpx.Response(409, json={"detail": detail})
        seconds = config["seconds"]
        ends = None if seconds is None else now + timedelta(seconds=seconds)
        run_id = body.get("run_id") or str(uuid.uuid4())
        run = self.runs[run_id] = {
            "id": run_id,
            "name": config["name"],
            "starts": now,
            "ends": ends,
            "result": config.get("result", "SUCCESS"),
            "error": config.get("error"),
        }
        wait = request.extensions["timeout"]["read"]
        if seconds is None or seconds > wait:
            self.lab.now += timedelta(seconds=wait)
            raise httpx.ReadTimeout("slow")
        self.lab.now = ends
        if isinstance(self.lose_the_answer, Exception):
            raise self.lose_the_answer
        if self.lose_the_answer_of == config["name"]:
            raise httpx.ReadError("dropped")
        if self.lose_the_answer:
            return httpx.Response(self.lose_the_answer)
        return httpx.Response(201, json=self.state(run))


class Lab:
    def __init__(self, sessions, monkeypatch):
        self.sessions, self.now = sessions, START
        self.execution = Execution(self)
        self.device_id: uuid.UUID
        self.versions: list[uuid.UUID] = []
        self._monkeypatch = monkeypatch
        self.while_the_creator_is_checked = None
        monkeypatch.setattr(apply_scheduler, "_utc_now", lambda: self.now)
        monkeypatch.setattr(apply_outcome, "_utc_now", lambda: self.now)
        monkeypatch.setattr(settings, "internal_api_token", "test-token")
        monkeypatch.setattr(settings, "apply_scheduler_interval_seconds", INTERVAL)
        monkeypatch.setattr(settings, "execution_service_url", "http://execution")

        async def yes(job):
            if self.while_the_creator_is_checked:
                await self.while_the_creator_is_checked()
            return True

        monkeypatch.setattr(apply_scheduler, "_creator_still_authorized", yes)
        real_client = httpx.AsyncClient
        transport = httpx.MockTransport(lambda request: self.execution.answer(request))
        monkeypatch.setattr(
            httpx, "AsyncClient", lambda **kw: real_client(transport=transport, **kw)
        )

    async def applies(self, *configs: dict, **job) -> list[uuid.UUID]:
        """One device, and one due apply per configuration, in that order."""
        ids = []
        async with self.sessions() as db:
            template = DeviceTemplate(name=f"t-{uuid.uuid4().hex[:8]}", sections=[])
            db.add(template)
            await db.flush()
            device = Device(
                name=template.name,
                template_id=template.id,
                topology_type=TopologyType.PHYSICAL,
                status=DeviceStatus.AVAILABLE,
                field_data={},
            )
            db.add(device)
            await db.flush()
            self.device_id = device.id
            for number, config in enumerate(configs, start=1):
                version = DeviceConfigVersion(
                    device_id=device.id,
                    version_number=number,
                    connection_type="Management",
                    config=config,
                    created_by=uuid.uuid4(),
                )
                db.add(version)
                await db.flush()
                self.versions.append(version.id)
                row = DeviceConfigApplyJob(
                    device_id=device.id,
                    version_id=version.id,
                    scheduled_for=START + timedelta(seconds=number - len(configs)),
                    status="pending",
                    created_by=uuid.uuid4(),
                    **job,
                )
                db.add(row)
                await db.flush()
                ids.append(row.id)
            await db.commit()
        return ids

    async def immediate(self, config: dict) -> None:
        """An immediate apply of a new version, through its route."""
        async with self.sessions() as db:
            version = DeviceConfigVersion(
                device_id=self.device_id,
                version_number=len(self.versions) + 1,
                connection_type="Management",
                config=config,
                created_by=uuid.uuid4(),
            )
            db.add(version)
            await db.commit()
            self.versions.append(version.id)
            admin = {"sub": str(uuid.uuid4()), "role": "admin"}
            answer = await apply_config_version(self.device_id, version.id, admin, "Bearer x", db)
        assert answer.status == "success"

    async def ticks(self, count: int) -> None:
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

    async def status(self, job_id) -> str:
        return (await self.row(job_id)).status

    async def row(self, job_id) -> DeviceConfigApplyJob:
        async with self.sessions() as db:
            return await db.get(DeviceConfigApplyJob, job_id)

    async def pointer(self) -> uuid.UUID | None:
        async with self.sessions() as db:
            return (await db.get(Device, self.device_id)).current_config_version_id


@pytest.fixture
async def lab(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield Lab(async_sessionmaker(engine, expire_on_commit=False), monkeypatch)
    await engine.dispose()


def _config(name: str, seconds: int | None = 1, **result) -> dict:
    return {"name": name, "seconds": seconds, **result}


WAIT = 30 + apply_outcome.EXECUTE_ANSWER_MARGIN_SECONDS


@pytest.mark.parametrize("ending", [{}, {"result": "FAILED", "error": "driver raised OSError"}])
@pytest.mark.parametrize(
    "seconds,lost",
    [
        (33, None),  # issue #2296 as filed: longer than the 30 seconds inventory waited
        (WAIT - 1, None),
        (WAIT + 1, None),
        (WAIT + 100, None),
        (5, httpx.ReadError("reset")),
        (5, httpx.RemoteProtocolError("dropped")),
        (5, 500),
        (5, 503),
    ],
)
async def test_a_job_ends_as_its_run_did_and_the_next_apply_waits_for_it(
    lab, seconds, lost, ending
):
    """However long the run takes and whatever becomes of its answer."""
    first, second = await lab.applies(_config("A", seconds, **ending), _config("B"))
    lab.execution.lose_the_answer = lost
    await lab.ticks(1)
    lab.execution.lose_the_answer = None
    await lab.ticks(12)
    row = await lab.row(first)
    expected = ("failed", ending["error"]) if ending else ("success", None)
    assert (row.status, row.error) == expected
    assert str(row.run_id) in lab.execution.runs
    assert await lab.status(second) == "success"
    assert [name for name, _ in lab.execution.sends] == ["A", "B"]
    a, b = lab.execution.runs.values()
    assert a["ends"] <= b["starts"]
    assert await lab.pointer() == lab.versions[1]


@pytest.mark.parametrize("status", ["PENDING", "RUNNING"])
async def test_a_run_still_going_keeps_its_job_running_and_the_next_one_waiting(
    lab, monkeypatch, status
):
    """`PENDING` while execution downloads the driver, `RUNNING` during its call."""
    first, second = await lab.applies(_config("A", WAIT + 100), _config("B"))
    state = lab.execution.state
    monkeypatch.setattr(lab.execution, "state", lambda run: {**state(run), "status": status})
    await lab.ticks(2)
    row = await lab.row(first)
    assert (row.status, row.error, row.fired_at) == ("running", None, None)
    assert await lab.status(second) == "pending"


async def test_a_send_that_never_arrived_is_sent_again_once_it_can_no_longer_start(lab):
    """Execution has no such run. Until the claim is stale the request may still be on its
    way, so the job stays; after that nothing of it can start (`start_by`)."""
    [job_id] = await lab.applies(_config("A"))
    lab.execution.lose_the_request = True
    await lab.ticks(1)
    lab.execution.lose_the_request = False
    while (lab.now - START).total_seconds() <= apply_scheduler.stale_running_after():
        await lab.ticks(1)
        assert (await lab.status(job_id), len(lab.execution.sends)) == ("running", 1)
    await lab.ticks(1)
    assert await lab.status(job_id) == "success"
    assert (len(lab.execution.sends), len(lab.execution.runs)) == (2, 1)


async def test_a_run_execution_never_finished_ends_its_job_as_not_known(lab):
    """The process that ran it died. The job says so, is not sent again, and lets the next
    apply of the device go."""
    first, second = await lab.applies(_config("A", None), _config("B"))
    await lab.ticks(1)
    while (lab.now - START).total_seconds() <= apply_scheduler.stale_running_after():
        await lab.ticks(1)
        assert (await lab.status(first), await lab.status(second)) == ("running", "pending")
    await lab.ticks(1)
    row = await lab.row(first)
    assert row.status == "failed"
    assert row.error.startswith("it is not known whether the configuration was applied")
    assert await lab.status(second) == "success"
    assert [name for name, _ in lab.execution.sends] == ["A", "B"]


async def test_a_job_waits_as_long_as_execution_does_not_say_how_its_run_ended(lab):
    """No answer about a run is no outcome, however old the claim: the sweep leaves the job
    and nothing is sent to its device."""
    first, second = await lab.applies(_config("A", WAIT + 1), _config("B"))
    await lab.ticks(1)
    lab.execution.answers_reads = False
    await lab.ticks(40)
    assert (lab.now - START).total_seconds() > 2 * apply_scheduler.stale_running_after()
    assert (await lab.status(first), await lab.status(second)) == ("running", "pending")
    lab.execution.answers_reads = True
    await lab.ticks(1)
    assert (await lab.status(first), await lab.status(second)) == ("success", "success")
    assert [name for name, _ in lab.execution.sends] == ["A", "B"]


async def test_a_busy_device_keeps_the_job_in_its_turn(lab):
    """Execution's refusal is known and nothing was sent: neither a failure nor a fire-time
    check that was not answered, so no bound of those runs."""
    first, second = await lab.applies(_config("A"), _config("B"))
    lab.execution.busy_until = START + timedelta(seconds=70)
    await lab.ticks(1)
    row = await lab.row(first)
    assert (row.status, row.claimed_at, row.fired_at, row.error) == ("pending", None, None, None)
    assert row.check_unanswered_since is None
    await lab.ticks(3)
    assert [name for name, _ in lab.execution.sends] == ["A", "A", "A", "A", "B"]
    assert (await lab.status(first), await lab.status(second)) == ("success", "success")


async def test_a_refusal_the_database_would_not_record_is_never_a_failure(lab, monkeypatch):
    """Execution said it started nothing, and putting the job back failed: not a crash to
    record as `failed`. The job stays, and is sent again once its claim is stale."""
    [job_id] = await lab.applies(_config("A"))
    lab.execution.busy_until = START + timedelta(seconds=1)
    real, left = apply_scheduler._requeue_not_started, [1]

    async def refuse(*args):
        if left:
            left.pop()
            raise RuntimeError("refused")
        await real(*args)

    monkeypatch.setattr(apply_scheduler, "_requeue_not_started", refuse)
    await lab.ticks(1)
    row = await lab.row(job_id)
    assert (row.status, row.error) == ("running", None)
    await lab.ticks(14)
    assert (await lab.status(job_id), len(lab.execution.runs)) == ("success", 1)


async def test_no_connection_is_held_while_execution_works(lab):
    """A send may wait two minutes, longer with a raised EXECUTION_TIMEOUT_SECONDS."""
    [job_id] = await lab.applies(_config("A"))
    real, held = lab.execution.answer, []
    async with lab.sessions() as db, httpx.AsyncClient() as client:

        def answer(request):
            held.append(db.in_transaction())
            return real(request)

        lab.execution.answer = answer
        job = await db.get(DeviceConfigApplyJob, job_id)
        await apply_scheduler.fire_job(db, job, client)
    assert (held, await lab.status(job_id)) == ([False], "success")


async def test_an_execution_that_is_down_is_asked_once_a_tick(lab):
    """Each read of a run may wait 5 seconds, so the first with no answer ends the round."""
    for name in ("A", "B"):
        await lab.applies(_config(name, WAIT + 1))
    async with lab.sessions() as db:
        for job in (await db.execute(select(DeviceConfigApplyJob))).scalars():
            job.status, job.claimed_at = "running", START
        await db.commit()
    asked = []

    def down(request):
        asked.append(request.method)
        raise httpx.ConnectError("down")

    lab.execution.answer = down
    keep = await apply_scheduler._settle_sent_jobs(lab.sessions, START)
    assert (asked, len(keep)) == (["GET"], 2)


async def test_a_refusal_puts_back_only_the_job_its_own_claim_holds(lab):
    """The scheduler that was refused paused, and another one claimed the job since: that
    one may be sending it, so it is not returned to the queue."""
    [job_id] = await lab.applies(_config("A"))
    theirs = START + timedelta(seconds=400)
    async with lab.sessions() as db:
        job = await db.get(DeviceConfigApplyJob, job_id)
        job.status, job.claimed_at = "running", theirs
        await db.commit()
        await apply_scheduler._requeue_not_started(db, job_id, START, "busy")
    row = await lab.row(job_id)
    assert (row.status, apply_scheduler._as_utc(row.claimed_at)) == ("running", theirs)


@pytest.mark.parametrize(
    "unusable",
    [httpx.Response(500), httpx.Response(200, text="{"), httpx.Response(200, json={})],
    ids=["500", "not JSON", "no status"],
)
async def test_a_run_that_cannot_be_read_holds_back_no_other_job(lab, unusable):
    """At every tick the first run asked about has no usable answer. The other device's job
    is settled all the same."""
    jobs = [(await lab.applies(_config(name, WAIT + 1)))[0] for name in ("A", "B")]
    real, asked_at = lab.execution.answer, set()

    def answer(request):
        if request.method == "GET" and lab.now not in asked_at:
            asked_at.add(lab.now)
            return unusable
        return real(request)

    lab.execution.answer = answer
    await lab.ticks(5)
    assert len(lab.execution.runs) == 2
    assert sorted([await lab.status(job) for job in jobs]) == ["running", "success"]


async def test_a_send_past_its_start_by_is_refused_and_tried_again(lab, monkeypatch):
    """The checks of the first try outlast the minute a claim may start its run in."""
    [job_id] = await lab.applies(_config("A"))
    slow = [apply_scheduler.START_WITHIN_SECONDS + 1]

    async def creator_check(job):
        if slow:
            lab.now += timedelta(seconds=slow.pop())
        return True

    monkeypatch.setattr(apply_scheduler, "_creator_still_authorized", creator_check)
    await lab.ticks(1)
    assert (await lab.status(job_id), len(lab.execution.runs)) == ("pending", 0)
    await lab.ticks(1)
    assert (await lab.status(job_id), len(lab.execution.runs)) == ("success", 1)


@pytest.mark.parametrize("refusals", [1, 1000])
async def test_an_outcome_the_database_refused_is_read_from_the_run_again(
    lab, monkeypatch, refusals
):
    """The run succeeded and storing that failed: never `scheduler crash`. Refused for as
    long as the claim can hold, the job says its outcome is not known, and the device's
    next apply is not held for good."""
    first, second = await lab.applies(_config("A"), _config("B"))
    real, left = apply_scheduler.move_current_config_pointer, [refusals]

    async def refuse(db, device_id, version_id, applied_at):
        if version_id == lab.versions[0] and left[0]:
            left[0] -= 1
            raise RuntimeError("refused")
        await real(db, device_id, version_id, applied_at)

    monkeypatch.setattr(apply_scheduler, "move_current_config_pointer", refuse)
    await lab.ticks(1)
    assert (await lab.status(first), await lab.status(second)) == ("running", "pending")
    await lab.ticks(1 if refusals == 1 else 14)
    row = await lab.row(first)
    if refusals == 1:
        assert (row.status, row.error) == ("success", None)
    else:
        assert row.status == "failed"
        assert row.error.startswith("it is not known whether the configuration was applied")
    assert await lab.status(second) == "success"
    assert [name for name, _ in lab.execution.sends] == ["A", "B"]


async def test_an_outcome_learned_late_leaves_the_pointer_of_a_newer_apply(lab):
    """A's run ended unheard, an immediate apply of B followed it, and A is settled last:
    the device has B, and its current version says so."""
    [job_id] = await lab.applies(_config("A", WAIT + 1))
    await lab.ticks(1)
    async with lab.sessions() as db:
        newer = DeviceConfigVersion(
            device_id=lab.device_id,
            version_number=9,
            connection_type="Management",
            config={},
            created_by=uuid.uuid4(),
        )
        db.add(newer)
        await db.flush()
        await apply_outcome.move_current_config_pointer(db, lab.device_id, newer.id, lab.now)
        await db.commit()
    await lab.ticks(1)
    assert await lab.status(job_id) == "success"
    assert await lab.pointer() == newer.id


@pytest.mark.parametrize("ahead", [-30, -10, 0, 10, 30])
@pytest.mark.parametrize("newest", ["the immediate apply", "the late one"])
async def test_an_outcome_learned_late_is_ordered_whatever_executions_clock_says(
    lab, newest, ahead
):
    """Within the 30 seconds the two clocks may differ by, the pointer names the run that
    started last. The answer of A is lost, and a short immediate apply of B runs right after
    A, or between A's claim and its start, while the job's creator is checked."""
    [job_id] = await lab.applies(_config("A", 3))
    lab.execution.ahead = timedelta(seconds=ahead)
    lab.execution.lose_the_answer_of = "A"
    if newest == "the late one":

        async def b_runs():
            lab.now += timedelta(seconds=1)
            await lab.immediate(_config("B", 2))

        lab.while_the_creator_is_checked = b_runs
    await lab.ticks(1)
    assert await lab.status(job_id) == "running"
    if newest == "the immediate apply":
        lab.now = START + timedelta(seconds=4)
        await lab.immediate(_config("B", 2))
        assert await lab.pointer() == lab.versions[1]
    await lab.ticks(1)
    assert await lab.status(job_id) == "success"
    started = [run["name"] for run in lab.execution.runs.values()]
    assert started == (["A", "B"] if newest == "the immediate apply" else ["B", "A"])
    assert await lab.pointer() == lab.versions[0 if newest == "the late one" else 1]


async def test_a_start_time_ahead_of_the_clock_does_not_hold_the_pointer(lab):
    """Execution's clock was a day ahead for one apply, and was then put right. The start
    time counts as at most 30 seconds from now, so an apply after that moves the pointer."""
    await lab.applies(_config("waits"))
    lab.execution.ahead = timedelta(days=1)
    await lab.immediate(_config("A"))
    lab.execution.ahead = timedelta(0)
    lab.now += timedelta(seconds=30)
    await lab.immediate(_config("B"))
    assert await lab.pointer() == lab.versions[2]


async def test_a_dry_run_is_settled_and_moves_no_pointer(lab):
    [job_id] = await lab.applies(_config("A", WAIT + 1), dry_run=True)
    await lab.ticks(2)
    assert (await lab.status(job_id), await lab.pointer()) == ("success", None)


def test_each_claim_names_a_run_of_its_own():
    """The same for one claim in whatever zone its time is written, another for the next."""
    job_id, elsewhere = uuid.uuid4(), timezone(timedelta(hours=5))
    run_id = apply_scheduler._run_id(job_id, START)
    assert apply_scheduler._run_id(job_id, START.astimezone(elsewhere)) == run_id
    assert apply_scheduler._run_id(job_id, START.replace(tzinfo=None)) == run_id
    assert apply_scheduler._run_id(job_id, START + timedelta(microseconds=1)) != run_id
    assert apply_scheduler._run_id(uuid.uuid4(), START) != run_id


@pytest.mark.parametrize("timeout", [1, 30, 600])
def test_the_wait_and_the_stale_threshold_follow_executions_own_bound(monkeypatch, timeout):
    """A raised EXECUTION_TIMEOUT_SECONDS moves both: the wait covers the driver call and an
    install of its dependencies (60 seconds), and a claim is stale only after a run that
    started at the last moment has ended."""
    monkeypatch.setattr(settings, "execution_timeout_seconds", timeout)
    wait = apply_outcome.execute_timeout().read
    assert wait >= timeout + 60
    bound = apply_scheduler.configure_run_bound_seconds(timeout)
    stale = apply_scheduler.stale_running_after()
    # 30 seconds for the clocks of the two hosts, which OPERATIONS.md tells operators.
    assert stale == apply_scheduler.START_WITHIN_SECONDS + bound + 30
    assert apply_scheduler.START_WITHIN_SECONDS + bound > wait
