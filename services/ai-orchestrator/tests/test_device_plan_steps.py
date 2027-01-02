"""The steps of a confirm: what is recorded before a request is sent, what a reader finds of
a confirm that stopped, and that the record carries a confirm of several steps (ADR 0020,
ADM-5, ADM-6, issue #2622).

A plan has one step today, its devices. The tests of several steps drive the store with a
confirm of four, as the later lanes of the issue send them: a template, the devices, a group,
and its members. The races of the mark and the close are in `test_device_plans_live_pg.py`.
"""

import asyncio
import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
import respx
from app.database import AsyncSessionLocal, Base, engine
from app.main import app
from app.models.device_plan import DevicePlan
from app.services import device_plan_flow as flow
from app.services import device_plan_inventory as inventory
from app.services import device_plan_store as store
from app.services.committer import Outcome, outcome_of
from app.services.device_plan_results import (
    HELD_UP_TEXT,
    LOST_ANSWER_TEXT,
    NOT_REACHED_TEXT,
    NOT_SENT_TEXT,
    HeldUp,
    RowOutcome,
    RowResult,
    StepEnd,
    merged_end,
    results_of_import,
)
from app.services.device_plan_steps import DEVICES, Step, read_steps
from sqlalchemy import DateTime, literal, select, update

from tests._plan_world import (
    ADMIN,
    OTHER_ADMIN,
    PAST_THE_LIMIT,
    headers,
    let_time_pass,
    make_world,
    outcomes,
)

CREATED = ("created", None)
LOST = ("not_known", LOST_ANSWER_TEXT)
NOT_KNOWN = StepEnd(Outcome.NOT_KNOWN)


@pytest.fixture
async def world(monkeypatch):
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    with respx.mock(assert_all_called=False) as router:
        made = make_world(monkeypatch, router)
        async with made.client:
            yield made
    app.dependency_overrides.clear()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


async def _stored(plan) -> DevicePlan:
    async with AsyncSessionLocal() as db:
        query = select(DevicePlan).where(DevicePlan.id == uuid.UUID(plan["id"]))
        return (await db.execute(query)).scalar_one()


async def _end_of(plan, step: str = DEVICES) -> StepEnd | None:
    return read_steps((await _stored(plan)).steps)[step].end


async def _listed(world, plan, person=ADMIN) -> dict:
    resp = await world.client.get("/admin/plans", headers=headers(person=person))
    [found] = [item for item in resp.json()["items"] if item["id"] == plan["id"]]
    return found


# --- The one step of today's plans --------------------------------------------------------


async def test_the_step_is_on_record_when_its_request_arrives_and_its_end_after(world):
    plan = await world.plan()
    assert (await _stored(plan)).steps is None
    seen = []

    async def look(_sent, honest):
        stored = await _stored(plan)
        seen.append((stored.state, stored.confirmed_by, stored.confirmed_by_name))
        [(name, step)] = read_steps(stored.steps).items()
        seen.append((name, step.end, step.sent_at == stored.confirmed_at.replace(tzinfo=UTC)))
        seen.append((step.runs_until - step.sent_at).total_seconds())
        return honest

    world.inventory.on_import = look
    done = (await world.confirm(plan)).json()
    assert seen == [("confirmed", ADMIN, "ada"), (DEVICES, None, True), 120.0]
    assert await _end_of(plan) == StepEnd(Outcome.DONE)
    # No answer says anything of the record.
    assert "steps" not in done and "steps" not in await _listed(world, plan)


@pytest.mark.parametrize(
    "answer, end",
    [
        (httpx.ConnectError("no"), StepEnd(Outcome.NOT_SENT, NOT_SENT_TEXT)),
        (
            httpx.Response(413, json={"detail": "too large"}),
            StepEnd(Outcome.REFUSED, "The inventory refused the request: too large"),
        ),
        (httpx.ReadTimeout("slow"), NOT_KNOWN),
        (httpx.Response(500), NOT_KNOWN),
        (httpx.Response(200, json={"rows": []}), NOT_KNOWN),
    ],
)
async def test_the_record_says_how_the_request_ended(world, answer, end):
    plan = await world.plan()
    world.inventory.on_import = lambda *_: answer
    assert (await world.confirm(plan)).status_code == 200
    assert await _end_of(plan) == end


class Stopped(RuntimeError):
    """The process that served the confirm is gone."""


async def _gone(*_args, **_kwargs):
    raise Stopped


def _stop_before_the_mark(patch, _world):
    patch.setattr(store, "mark_confirmed", _gone)


def _stop_after_the_mark(patch, _world):
    patch.setattr(inventory, "send_import", _gone)


def _stop_while_the_request_is_out(_patch, world):
    """Inventory wrote the devices, and nobody is left to read its answer."""

    def answer(*_):
        raise Stopped

    world.inventory.on_import = answer


def _stop_before_the_end_is_stored(patch, _world):
    patch.setattr(store, "store_results", _gone)


SENT = [CREATED, CREATED]
STOPS = {
    "before the mark": (_stop_before_the_mark, 0, None),
    "after the mark, before the request": (_stop_after_the_mark, 0, [LOST, LOST]),
    "while the request is out": (_stop_while_the_request_is_out, 1, SENT),
    "after the answer, before its end is stored": (_stop_before_the_end_is_stored, 1, SENT),
}


async def _every_reader(world, plan) -> list[dict]:
    """The plan as each route that reads it answers: to its person, to another admin, and to
    a second confirm."""
    answers = [await world.get(plan), await world.get(plan, OTHER_ADMIN), await world.confirm(plan)]
    assert [resp.status_code for resp in answers] == [200, 200, 200]
    return [{**resp.json(), "mine": None} for resp in answers]


@pytest.mark.parametrize("first", ["the list", "a reader"])
@pytest.mark.parametrize("stop", STOPS)
async def test_a_confirm_that_stopped_is_closed_by_the_first_read_after_its_time(
    world, stop, first
):
    how, writes, words = STOPS[stop]
    plan = await world.plan()
    with pytest.MonkeyPatch.context() as patch, pytest.raises(Stopped):
        how(patch, world)
        await world.confirm(plan)
    world.inventory.on_import = None
    assert len(world.inventory.writes) == writes
    if words is None:
        # Never confirmed: it is the plan it was, and can be confirmed.
        assert (await world.get(plan)).json() == plan
        assert outcomes((await world.confirm(plan)).json()) == [CREATED, CREATED]
        return

    # Inside the step's time nobody closes it or says a word of its devices.
    await let_time_pass(AsyncSessionLocal, plan, 110)
    for read in [*await _every_reader(world, plan), await _listed(world, plan)]:
        assert (read["state"], read["outcomes"], read["finished_at"]) == ("confirmed", {}, None)
    assert (await _stored(plan)).state == "confirmed" and await _end_of(plan) is None

    await let_time_pass(AsyncSessionLocal, plan, 15)
    if first == "the list":
        # It asks inventory nothing, so it knows less than a reader of the plan.
        asked = len(world.inventory.requests)
        listed = await _listed(world, plan)
        assert (listed["state"], listed["outcomes"]) == ("done", {"not_known": 2})
        assert listed["finished_at"] is None and len(world.inventory.requests) == asked
        assert (await _stored(plan)).state == "done"
    read, *others = await _every_reader(world, plan)
    assert (read["state"], outcomes(read)) == ("done", words)
    assert read["finished_at"] and all(other == read for other in others)
    assert (await _stored(plan)).state == "done" and await _end_of(plan) == NOT_KNOWN
    assert (await _listed(world, plan))["outcomes"] == read["outcomes"]
    assert len(world.inventory.writes) == writes


async def test_a_confirm_whose_process_ends_after_the_end_is_stored_is_done(world):
    plan = await world.plan()
    with pytest.MonkeyPatch.context() as patch, pytest.raises(Stopped):
        patch.setattr(flow, "settle", _gone)
        await world.confirm(plan)
    assert outcomes((await world.get(plan)).json()) == [CREATED, CREATED]


@pytest.mark.parametrize("closed_first", [True, False])
async def test_a_confirm_that_wakes_up_after_its_time_sends_nothing(
    world, monkeypatch, closed_first
):
    """Alive, and held up between the mark and the request until its time is over. It knows that
    nothing was sent, says so even when a reader has closed the plan as not known, and the
    devices can be planned again."""
    monkeypatch.setattr(inventory, "IMPORT_TIMEOUT_SECONDS", 0.05)
    plan, mark, closed = await world.plan(), store.mark_confirmed, []

    async def held_up(*args, **kwargs):
        deadline = await mark(*args, **kwargs)
        await let_time_pass(AsyncSessionLocal, plan)
        await asyncio.sleep(0.06)
        if closed_first:
            closed.append(outcomes((await world.get(plan)).json()))
        return deadline

    monkeypatch.setattr(store, "mark_confirmed", held_up)
    late = (await world.confirm(plan)).json()
    assert not world.inventory.writes
    assert closed == ([[LOST, LOST]] if closed_first else [])
    assert outcomes(late) == [("not_tried", HELD_UP_TEXT)] * 2
    assert await _end_of(plan) == StepEnd(Outcome.NOT_SENT, HELD_UP_TEXT)
    assert (await world.get(plan)).json() == late
    again = await world.client.post(f"/admin/plans/{plan['id']}/again", headers=headers())
    assert (again.status_code, again.json()["devices"]) == (201, 2)


@pytest.mark.parametrize("answered", [False, True])
async def test_an_import_that_left_is_never_called_held_up(world, monkeypatch, answered):
    """Its time ran out on the way, or the process stood still until after it and then had the
    answer. Only an import that did not leave is not tried."""
    monkeypatch.setattr(inventory, "IMPORT_TIMEOUT_SECONDS", 1.0)
    plan = await world.plan()

    async def late(_sent, honest):
        if answered:
            time.sleep(1.1)
            return honest
        world.inventory.devices.clear()
        await asyncio.Event().wait()

    world.inventory.on_import = late
    done = (await world.confirm(plan)).json()
    assert len(world.inventory.writes) == 1
    assert outcomes(done) == [CREATED if answered else LOST] * 2
    again = await world.client.post(f"/admin/plans/{plan['id']}/again", headers=headers())
    assert (again.status_code, again.json()["detail"]["code"]) == (409, "nothing_left")


@pytest.mark.parametrize(
    "end", [HeldUp("x"), httpx.ConnectError("x"), httpx.Response(413), httpx.ReadTimeout("x")]
)
def test_a_row_the_rehearsal_refused_keeps_its_reason_however_the_import_ended(end):
    rows = [{"number": 1, "name": "a", "refused": None}, {"number": 2, "refused": "taken"}]
    _, results = results_of_import(rows, end)
    assert results[2] == RowResult(RowOutcome.NOT_TRIED, "taken") != results[1]


async def test_a_cancelled_confirm_is_closed_like_one_that_stopped(world):
    plan, sent = await world.plan(), asyncio.Event()

    async def forever(*_):
        world.inventory.devices.clear()
        sent.set()
        await asyncio.Event().wait()

    world.inventory.on_import = forever
    confirming = asyncio.create_task(world.confirm(plan))
    await asyncio.wait_for(sent.wait(), 10)
    confirming.cancel()
    with pytest.raises(asyncio.CancelledError):
        await confirming
    assert (await world.get(plan)).json()["state"] == "confirmed"
    await let_time_pass(AsyncSessionLocal, plan)
    assert outcomes((await world.get(plan)).json()) == [LOST, LOST]


async def test_a_first_read_that_learns_nothing_still_says_when_the_plan_was_done(world):
    """Its time was over before the list of the template's devices was read."""
    plan = await world.plan()
    world.inventory.on_import = lambda *_: httpx.ReadTimeout("slow")
    with pytest.MonkeyPatch.context() as patch, pytest.raises(Stopped):
        _stop_before_the_end_is_stored(patch, world)
        await world.confirm(plan)
    await let_time_pass(AsyncSessionLocal, plan)
    world.inventory.on_list = lambda *_: TimeoutError()
    read = (await world.get(plan)).json()
    assert outcomes(read) == [LOST, LOST] and read["finished_at"]
    assert (await world.get(plan)).json() == read


async def test_an_answer_that_comes_after_the_plan_was_closed_is_added(world):
    plan = await world.plan()

    async def slow(_sent, honest):
        await let_time_pass(AsyncSessionLocal, plan)
        world.inventory.on_list = world.inventory.on_search = lambda *_: httpx.Response(500)
        assert outcomes((await world.get(plan)).json()) == [LOST, LOST]
        return honest

    world.inventory.on_import = slow
    assert outcomes((await world.confirm(plan)).json()) == [CREATED, CREATED]
    assert await _end_of(plan) == StepEnd(Outcome.DONE)


async def test_the_time_is_judged_by_the_databases_clock(world, monkeypatch):
    """A service whose own clock is hours ahead does not close a plan that is being written."""

    class Ahead(datetime):
        @classmethod
        def now(cls, tz=None):
            return super().now(tz) + timedelta(hours=5)

    plan = await world.plan()

    async def look(_sent, honest):
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(store, "datetime", Ahead)
            assert (await world.get(plan)).json()["state"] == "confirmed"
        return honest

    world.inventory.on_import = look
    assert (await world.confirm(plan)).json()["outcomes"] == {"created": 2}


@pytest.mark.parametrize("seconds, sent", [(None, 1), (30.0, 1), (0.0, 0), (-5.0, 0)])
async def test_an_import_is_sent_only_before_its_deadline(world, seconds, sent):
    clock = asyncio.get_running_loop().time
    deadline = None if seconds is None else clock() + seconds
    end = await inventory.send_import(
        headers()["Authorization"].split()[1], [], dry_run=False, template=None, deadline=deadline
    )
    assert len(world.inventory.writes) == sent
    assert outcome_of(end) is (Outcome.DONE if sent else Outcome.NOT_SENT)


@pytest.mark.parametrize("seconds", [0.05, 30.0])
async def test_an_import_ends_by_its_deadline_or_its_own_limit(world, monkeypatch, seconds):
    """Whichever comes first: a step that may take longer gives the import no longer."""
    monkeypatch.setattr(inventory, "IMPORT_TIMEOUT_SECONDS", 30.05 - seconds)

    async def never(*_):
        await asyncio.Event().wait()

    world.inventory.on_import = never
    deadline = asyncio.get_running_loop().time() + seconds
    sending = inventory.send_import(
        headers()["Authorization"].split()[1], [], dry_run=False, template=None, deadline=deadline
    )
    end = await asyncio.wait_for(sending, 10)
    # It was sent, so nobody may call it not sent.
    assert isinstance(end, TimeoutError) and outcome_of(end) is Outcome.NOT_KNOWN


# --- A confirm of several steps ------------------------------------------------------------


TEMPLATE, GROUP, MEMBERS = "template", "group:1", "members:1"
MADE, GROUP_MADE = str(uuid.uuid4()), str(uuid.uuid4())


async def _mark(plan, step: str, seconds: float = 30.0, person=ADMIN) -> float | None:
    async with AsyncSessionLocal() as db:
        key = uuid.UUID(plan["id"])
        if step == TEMPLATE:
            return await store.mark_confirmed(db, key, person, "ada", step, seconds=seconds)
        return await store.mark_step(db, key, step, seconds=seconds)


async def _store(plan, results=None, **kwargs) -> DevicePlan:
    async with AsyncSessionLocal() as db:
        return await store.store_results(db, uuid.UUID(plan["id"]), results or {}, **kwargs)


async def test_the_record_carries_a_template_the_devices_a_group_and_its_members(world):
    """Each step with when it was sent, how it ended, its reason, and the ids it learned; and
    until the last one is stored nobody reads the plan as done."""
    plan = await world.plan()
    created = RowResult(RowOutcome.CREATED)
    refused = RowResult(RowOutcome.REFUSED, "taken")
    ends = {
        TEMPLATE: StepEnd(Outcome.DONE, ids={"template": MADE}),
        DEVICES: StepEnd(Outcome.DONE, ids={"1": str(uuid.uuid4())}),
        GROUP: StepEnd(Outcome.DONE, ids={"group": GROUP_MADE}),
        MEMBERS: StepEnd(Outcome.REFUSED, "no such group", rows={1: refused}),
    }
    for name, end in ends.items():
        assert await _mark(plan, name) is not None
        marked = read_steps((await _stored(plan)).steps)
        assert list(marked)[-1] == name and marked[name].end is None
        results = {1: created, 2: refused} if name == DEVICES else None
        await _store(plan, results, ends={name: end}, steps_follow=name != MEMBERS)
        if name != MEMBERS:
            read, listed = (await world.get(plan)).json(), await _listed(world, plan)
            assert (read["state"], read["outcomes"]) == ("confirmed", {})
            assert (listed["state"], listed["outcomes"]) == ("confirmed", {})
            assert read["finished_at"] is None
    stored = await _stored(plan)
    steps = read_steps(stored.steps)
    assert {name: step.end for name, step in steps.items()} == ends
    assert list(steps) == list(ends)
    assert all(step.runs_until - step.sent_at == timedelta(seconds=30) for step in steps.values())
    assert stored.confirmed_at.replace(tzinfo=UTC) == steps[TEMPLATE].sent_at
    read = (await world.get(plan)).json()
    assert (read["state"], outcomes(read)) == ("done", [CREATED, ("refused", "taken")])


@pytest.mark.parametrize("devices", ["not sent", "sent", "stored"])
async def test_a_plan_closed_between_two_steps_says_what_was_never_sent(world, devices):
    world.inventory.store("leaf-02", OTHER_ADMIN)
    plan = await world.plan()
    taken = ("not_tried", "Device with name 'leaf-02' already exists")
    assert await _mark(plan, TEMPLATE) is not None
    await _store(plan, ends={TEMPLATE: StepEnd(Outcome.DONE, ids={"t": MADE})}, steps_follow=True)
    if devices != "not sent":
        assert await _mark(plan, DEVICES) is not None
    if devices == "stored":
        known = {
            1: RowResult(RowOutcome.CREATED),
            2: RowResult(RowOutcome.NOT_TRIED, taken[1]),
        }
        await _store(plan, known, ends={DEVICES: StepEnd(Outcome.DONE)}, steps_follow=True)
    # Each step has a time of its own, and here the last one that was marked ends last.
    await let_time_pass(AsyncSessionLocal, plan, 25)
    assert (await _stored(plan)).state == "confirmed"
    assert (await world.get(plan)).json()["state"] == "confirmed"
    await let_time_pass(AsyncSessionLocal, plan, 10)
    read = (await world.get(plan)).json()
    first = {"not sent": ("not_tried", NOT_REACHED_TEXT), "sent": LOST, "stored": CREATED}[devices]
    assert (read["state"], outcomes(read)) == ("done", [first, taken])
    steps = read_steps((await _stored(plan)).steps)
    assert steps[TEMPLATE].end == StepEnd(Outcome.DONE, ids={"t": MADE})
    assert (DEVICES in steps) is (devices != "not sent")
    if devices == "sent":
        assert steps[DEVICES].end == NOT_KNOWN

    # Whatever the confirm that lost does next, it marks no step, and "not tried" stays true.
    for step in (DEVICES, GROUP, MEMBERS):
        assert await _mark(plan, step) is None
    assert list(read_steps((await _stored(plan)).steps)) == list(steps)
    assert (await world.get(plan)).json() == read


async def test_a_plan_with_no_row_is_done_when_its_last_step_is_stored(world):
    plan = await world.plan()
    async with AsyncSessionLocal() as db:
        await db.execute(update(DevicePlan).values(rows=[], device_count=0))
        await db.commit()
    assert await _mark(plan, TEMPLATE) is not None
    await _store(plan, ends={TEMPLATE: REFUSED})
    read, listed = (await world.get(plan)).json(), await _listed(world, plan)
    assert (read["state"], read["outcomes"]) == (listed["state"], listed["outcomes"])
    assert (read["state"], read["outcomes"]) == ("done", {})


async def test_a_later_step_gives_the_plan_time_again(world):
    plan = await world.plan()
    # Together more than one step's 30 seconds, and each well short of it: SQLite's clock counts
    # whole seconds.
    assert await _mark(plan, TEMPLATE) is not None
    await let_time_pass(AsyncSessionLocal, plan, 20)
    assert await _mark(plan, DEVICES) is not None
    await let_time_pass(AsyncSessionLocal, plan, 20)
    assert (await world.get(plan)).json()["state"] == "confirmed"


@pytest.mark.parametrize("seconds", [(90, 30), (30, 90)])
async def test_a_plan_is_not_closed_while_any_marked_step_may_still_be_sent(world, seconds):
    """Two groups sent side by side, whose times differ: the one marked last says nothing of
    how long the other may take."""
    plan = await world.plan()
    assert await _mark(plan, TEMPLATE) is not None
    for step, its_time in zip((GROUP, "group:2"), seconds, strict=True):
        assert await _mark(plan, step, its_time) is not None
    await let_time_pass(AsyncSessionLocal, plan, 85)
    assert (await world.get(plan)).json()["state"] == "confirmed"
    assert (await _listed(world, plan))["state"] == "confirmed"
    await let_time_pass(AsyncSessionLocal, plan, 10)
    assert (await world.get(plan)).json()["state"] == "done"


async def test_a_plan_is_closed_at_the_end_of_its_last_steps_time_and_not_before(
    world, monkeypatch
):
    """To the microsecond: the database's clock stands where the test puts it, since SQLite's
    own counts whole seconds and goes on while a test runs."""
    at = datetime(2027, 1, 1, 9, 30, tzinfo=UTC)
    clock = SimpleNamespace(
        now=lambda: literal(at, DateTime(timezone=True)), count=store.func.count
    )
    monkeypatch.setattr(store, "func", clock)
    plan = await world.plan()
    short_of_it = timedelta(seconds=30, microseconds=-1)
    for step in (TEMPLATE, DEVICES):
        assert await _mark(plan, step) is not None
        at += short_of_it
        assert (await _listed(world, plan))["state"] == "confirmed"
        assert (await world.get(plan)).json()["state"] == "confirmed"
    at += timedelta(microseconds=1)
    assert (await _listed(world, plan))["state"] == "done"


async def test_no_step_is_marked_twice_out_of_turn_or_for_somebody_else(world):
    plan = await world.plan()
    unchanged = (await _stored(plan)).steps
    assert await _mark(plan, DEVICES) is None, "the plan is not confirmed"
    assert await _mark(plan, TEMPLATE, person=OTHER_ADMIN) is None
    assert ((await _stored(plan)).steps, (await world.get(plan)).json()) == (unchanged, plan)
    assert await _mark(plan, TEMPLATE) is not None
    first = (await _stored(plan)).steps
    assert await _mark(plan, TEMPLATE) is None, "another confirm was first"
    assert await _mark(plan, DEVICES) is not None
    assert await _mark(plan, DEVICES) is None
    stored = (await _stored(plan)).steps
    assert list(stored) == [TEMPLATE, DEVICES] and stored[TEMPLATE] == first[TEMPLATE]
    assert await _mark({"id": str(uuid.uuid4())}, TEMPLATE) is None


async def test_the_time_of_a_step_is_over_for_the_confirm_before_it_is_for_a_reader(world):
    """Also where the session was in a transaction, whose `now()` is its beginning."""
    plan = await world.plan()
    clock = asyncio.get_running_loop().time
    async with AsyncSessionLocal() as db:
        await db.execute(select(DevicePlan.id))
        assert db.in_transaction()
        before = clock()
        commits = []
        commit = db.commit

        async def counted():
            commits.append(db.in_transaction())
            await commit()

        db.commit = counted
        deadline = await store.mark_confirmed(
            db, uuid.UUID(plan["id"]), ADMIN, "ada", TEMPLATE, seconds=30.0
        )
    assert before + 30.0 <= deadline <= clock() + 30.0
    # The transaction it was called in is ended first, and its own is committed.
    assert commits == [True, True]


# --- What is learned of a step is never lost --------------------------------------------------


DONE_WITH_ID = StepEnd(Outcome.DONE, ids={"template": MADE})
REFUSED = StepEnd(Outcome.REFUSED, "taken")
TOLD = StepEnd(Outcome.NOT_KNOWN, "the database failed")
CHANGED = StepEnd(Outcome.DONE, "changed since")


@pytest.mark.parametrize(
    "stored, new, together",
    [
        (None, NOT_KNOWN, NOT_KNOWN),
        (NOT_KNOWN, DONE_WITH_ID, DONE_WITH_ID),
        (NOT_KNOWN, REFUSED, REFUSED),
        (NOT_KNOWN, TOLD, TOLD),
        (TOLD, NOT_KNOWN, TOLD),
        (TOLD, StepEnd(Outcome.NOT_KNOWN, "another reason"), TOLD),
        (TOLD, REFUSED, REFUSED),
        (TOLD, DONE_WITH_ID, DONE_WITH_ID),
        (DONE_WITH_ID, NOT_KNOWN, DONE_WITH_ID),
        (DONE_WITH_ID, REFUSED, DONE_WITH_ID),
        # What was seen of a step after it was done, a template that is not as it was sent.
        (DONE_WITH_ID, CHANGED, StepEnd(Outcome.DONE, "changed since", DONE_WITH_ID.ids)),
        (CHANGED, DONE_WITH_ID, StepEnd(Outcome.DONE, "changed since", DONE_WITH_ID.ids)),
        (REFUSED, DONE_WITH_ID, StepEnd(Outcome.REFUSED, "taken", DONE_WITH_ID.ids)),
        (
            StepEnd(Outcome.NOT_KNOWN, ids={"a": "1"}, rows={1: RowResult(RowOutcome.CREATED)}),
            StepEnd(
                Outcome.DONE,
                ids={"a": "2", "b": "3"},
                rows={n: RowResult(RowOutcome.NOT_KNOWN) for n in (1, 2)},
            ),
            StepEnd(
                Outcome.DONE,
                ids={"a": "1", "b": "3"},
                rows={1: RowResult(RowOutcome.CREATED), 2: RowResult(RowOutcome.NOT_KNOWN)},
            ),
        ),
        # Two that both know a row: the first is kept, as for the plan's own rows.
        (
            StepEnd(Outcome.NOT_KNOWN, rows={1: RowResult(RowOutcome.CREATED)}),
            StepEnd(Outcome.DONE, rows={1: RowResult(RowOutcome.REFUSED, "taken")}),
            StepEnd(Outcome.DONE, rows={1: RowResult(RowOutcome.CREATED)}),
        ),
    ],
)
def test_two_writers_of_one_steps_end(stored, new, together):
    assert merged_end(stored, new) == together


@pytest.mark.parametrize("end", [None, NOT_KNOWN, TOLD, DONE_WITH_ID])
def test_a_step_reads_back_as_it_was_stored(end):
    now = datetime(2027, 1, 1, 9, 30, 0, 123456, tzinfo=UTC)
    rows = {500: RowResult(RowOutcome.REFUSED, "taken", "why")}
    if end is DONE_WITH_ID:
        end = StepEnd(end.outcome, end.reason, end.ids, rows)
    step = Step(now, now + timedelta(seconds=PAST_THE_LIMIT), end)
    assert Step.read(json.loads(json.dumps(step.stored()))) == step
