"""Postgres-live proofs of the device plans (ADR 0020, issues #2592, #2608, #2622): one plan
is written once however many confirm it at the same moment, a reader that settles a plan and
the confirm that wrote it can end in either order, a stored plan reads back exactly as it was
shown, and no pooled connection is held while the model or inventory is waited for. The mark
of a step and a reader's close of the plan exclude each other, in both orders and at the same
moment. The same holds for a plan of 500 rows from a table, for one that creates a template, and
for one that creates a template and devices on it, and the migrations that made room for tables,
for steps, and for templates leave the plans stored before them as they were.

SQLite, which the unit suites run on, has no row lock and no pool to show these with. The
routes run as they are, each request with a session of its own from a small pool, in a
scratch schema; the model and inventory are the doubles of `tests/_plan_world.py`.

Env contract identical to the other live suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED).
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx
from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.device_plan import DevicePlan
from app.services import device_plan_flow as flow
from app.services import device_plan_store as store
from app.services import device_plan_table_flow
from app.services.committer import Outcome
from app.services.device_plan_results import (
    DATABASE_UNAVAILABLE_REASON,
    LOST_ANSWER_TEXT,
    NOT_LOOKED_UP_TEXT,
    NOT_REACHED_TEXT,
)
from app.services.device_plan_steps import DEVICES, TEMPLATE, Step, read_steps, stored_steps
from app.services.device_plan_template_ends import LOST_TEMPLATE_TEXT, TEMPLATE_UNREAD_TEXT
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target, scratch_schema
from sqlalchemy import delete, event, select, text, update
from sqlalchemy.exc import IntegrityError, InvalidRequestError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._plan_world import (
    ADMIN,
    FROM_A_TEXT,
    FROM_A_TEXT_FINGERPRINT,
    OTHER_ADMIN,
    TYPED,
    device,
    given_field,
    headers,
    let_time_pass,
    make_world,
    outcomes,
)
from tests._tables import columns_form, form, mapped

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")

POOL_SIZE = 3
# Plans confirmed twice, or marked and closed, at the same moment.
ROUNDS = 60
CREATED = ("created", None)


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture
async def world(monkeypatch):
    async with scratch_schema(PG_DSN, Base.metadata, "device_plans") as schema:
        engine = create_async_engine(
            PG_DSN,
            connect_args={"server_settings": {"search_path": schema}},
            pool_size=POOL_SIZE,
            max_overflow=0,
            pool_timeout=5,
        )
        await assert_connected_schema(engine, schema)
        factory = async_sessionmaker(engine, expire_on_commit=False)

        async def own_session():
            async with factory() as session:
                yield session

        with respx.mock(assert_all_called=False) as router:
            made = make_world(monkeypatch, router)
            made.held = lambda: engine.sync_engine.pool.checkedout()
            made.factory = factory
            app.dependency_overrides[get_db] = own_session
            async with made.client:
                try:
                    yield made
                finally:
                    app.dependency_overrides.clear()
                    await engine.dispose()


async def _set(world, plan, **values) -> None:
    async with world.factory() as db:
        where = DevicePlan.id == uuid.UUID(plan["id"])
        await db.execute(update(DevicePlan).where(where).values(**values))
        await db.commit()


async def test_two_confirms_at_the_same_moment_send_one_import(world):
    async def slowly(_sent, honest):
        await asyncio.sleep(0.001)
        return honest

    world.inventory.on_import = slowly
    for number in range(ROUNDS):
        names = [f"r{number}-a", f"r{number}-b"]
        world.model.answer = {"devices": [device(n, ip="10.0.0.1") for n in names]}
        plan = await world.plan("r")
        answers = await asyncio.gather(*(world.confirm(plan) for _ in range(2)))
        assert [resp.status_code for resp in answers] == [200, 200]
        # The one that was second reads what the first has written so far.
        assert {resp.json()["state"] for resp in answers} <= {"confirmed", "done"}
        assert len(world.inventory.writes) == number + 1
        final = (await world.get(plan)).json()
        assert outcomes(final) == [CREATED, CREATED]


async def test_a_plan_reads_back_exactly_as_it_was_shown(world):
    values = {"ip": "10.0.0.1\u200b", "port": 1e300}
    world.model.answer = {
        "devices": [device(" leaf \u00e9\u4e2d", **values), device("x1", ip="i", port=22.0)],
        "explanation": "caf\u00e9",
    }
    plan = await world.plan()
    assert (await world.get(plan)).json() == plan
    assert plan["rows"][0]["marks"]["name"] == ["not_in_text", "outer_space"]
    assert plan["rows"][0]["marks"]["values"]["ip"] == ["not_in_text", "hidden_characters"]
    # The confirm computes the fingerprint again from what is stored.
    assert (await world.confirm(plan)).json()["outcomes"] == {"created": 2}
    [write] = world.inventory.writes
    assert write.items[0]["field_data"] == {**values, "password": TYPED}


async def test_a_plan_altered_in_the_database_is_not_written(world):
    plan = await world.plan()
    rows = [{**row, "values": {"ip": "10.9.9.9"}} for row in _stored_rows(plan)]
    await _set(world, plan, rows=rows)
    assert (await world.confirm(plan)).status_code == 409
    assert not world.inventory.writes


def _stored_rows(plan):
    return [{k: v for k, v in row.items() if k not in ("result", "reason")} for row in plan["rows"]]


@pytest.mark.parametrize("quota", [0, 10**9])
async def test_no_connection_is_held_while_the_model_or_inventory_is_waited_for(
    world, monkeypatch, quota
):
    monkeypatch.setattr(settings, "ai_daily_token_quota", quota)
    held: dict[str, set[int]] = {
        what: set() for what in ("template", "model", "check", "write", "search")
    }

    async def before():
        held["template"].add(world.held())

    async def during():
        held["model"].add(world.held())

    def seen(what, answer=None):
        def look(_sent, honest):
            held[what].add(world.held())
            world.inventory.devices.clear()
            return answer or honest

        return look

    world.inventory.before_template = before
    world.model.during = during
    world.inventory.on_rehearsal = seen("check")
    world.inventory.on_import = seen("write", httpx.ReadTimeout("slow"))
    world.inventory.on_list = world.inventory.on_search = seen("search")
    # The third row is refused by the rehearsal, so there is a rest to plan again.
    world.model.answer["devices"].append(device("leaf-03"))
    plan = await world.plan()
    refined = await world.client.post(
        f"/admin/plans/{plan['id']}/refine", json={"remark": "x"}, headers=headers()
    )
    assert refined.status_code == 201
    assert (await world.confirm(plan)).json()["outcomes"] == {"not_known": 2, "not_tried": 1}
    held["search"].clear()
    assert (await world.get(plan)).json()["outcomes"] == {"not_known": 2, "not_tried": 1}
    again = await world.client.post(f"/admin/plans/{plan['id']}/again", headers=headers())
    assert again.status_code == 201
    assert held == {what: {0} for what in held}


async def test_many_drafts_at_once_leave_the_pool_to_others(world, monkeypatch):
    monkeypatch.setattr(settings, "ai_daily_token_quota", 10**9)
    everyone_asked, let_go = asyncio.Event(), asyncio.Event()

    async def wait():
        if len(world.model.calls) == 30:
            everyone_asked.set()
        await let_go.wait()

    world.model.during = wait
    drafts = [asyncio.create_task(world.draft()) for _ in range(30)]
    # Ten times the pool wait for the model, and another request is served at once.
    await asyncio.wait_for(everyone_asked.wait(), 30)
    quota = await asyncio.wait_for(world.client.get("/quota", headers=headers()), 5)
    assert quota.status_code == 200
    let_go.set()
    assert {resp.status_code for resp in await asyncio.gather(*drafts)} == {201}


async def test_a_confirm_beside_a_refinement_of_the_same_plan(world):
    """The refinement reads the plan, the confirm writes it, and the refinement goes on: its
    new plan shows the names as taken, and the confirmed one is as it was."""
    plan = await world.plan()
    asked, let_go = asyncio.Event(), asyncio.Event()

    async def wait():
        asked.set()
        await let_go.wait()

    world.model.during = wait
    refining = asyncio.create_task(
        world.client.post(
            f"/admin/plans/{plan['id']}/refine", json={"remark": "x"}, headers=headers()
        )
    )
    await asyncio.wait_for(asked.wait(), 10)
    confirmed = (await world.confirm(plan)).json()
    assert confirmed["outcomes"] == {"created": 2}
    let_go.set()
    refined = (await refining).json()
    assert refined["refused"] == 2 and refined["state"] == "open"
    assert (await world.get(plan)).json() == confirmed
    assert len(world.inventory.writes) == 1


def _first_created_second(reason):
    def answer(honest):
        body = honest.json()
        body["rows"][1] |= {"action": "reject", "reason": reason}
        return httpx.Response(200, json=body)

    return answer


@pytest.mark.parametrize("reason", ["a judgment of the row", DATABASE_UNAVAILABLE_REASON])
@pytest.mark.parametrize("first", ["reader", "writer"])
async def test_a_reader_and_the_confirm_settle_one_plan_in_either_order(world, first, reason):
    """The import takes longer than its own bound as the reader sees it, so both write what
    they know. Whoever is last, what inventory said of a row is not lost."""
    plan = await world.plan()
    sent, answer_now = asyncio.Event(), asyncio.Event()
    looked, look_on = asyncio.Event(), asyncio.Event()

    async def held_import(_sent, honest):
        del world.inventory.devices["leaf-02"]
        sent.set()
        await answer_now.wait()
        return _first_created_second(reason)(honest)

    world.inventory.on_import = held_import
    confirming = asyncio.create_task(world.confirm(plan))
    await asyncio.wait_for(sent.wait(), 10)
    await let_time_pass(world.factory, plan)
    if first == "reader":
        read = (await world.get(plan)).json()
        assert outcomes(read) == [CREATED, ("not_known", LOST_ANSWER_TEXT)]
        answer_now.set()
        written = (await confirming).json()
    else:

        async def held_search(_request, honest):
            looked.set()
            await look_on.wait()
            return honest

        world.inventory.on_list = held_search
        reading = asyncio.create_task(world.get(plan))
        await asyncio.wait_for(looked.wait(), 10)
        world.inventory.on_list = None
        answer_now.set()
        written = (await confirming).json()
        look_on.set()
        assert outcomes((await reading).json()) == [CREATED, ("refused", reason)]
    assert outcomes(written) == [CREATED, ("refused", reason)]
    assert (await world.get(plan)).json() == written


async def test_inventorys_reason_for_an_unknown_row_outlives_a_reader_that_knows_less(world):
    plan = await world.plan()
    world.inventory.on_list = world.inventory.on_search = lambda *_: httpx.Response(500)

    def rejected(_sent, honest):
        world.inventory.devices.pop("leaf-02")
        return _first_created_second(DATABASE_UNAVAILABLE_REASON)(honest)

    world.inventory.on_import = rejected
    done = (await world.confirm(plan)).json()
    assert outcomes(done)[1] == ("not_known", NOT_LOOKED_UP_TEXT)
    async with world.factory() as db:
        lost = store.RowResult(store.RowOutcome.NOT_KNOWN, LOST_ANSWER_TEXT)
        await store.store_results(db, uuid.UUID(plan["id"]), {1: lost, 2: lost})
    world.inventory.on_list = world.inventory.on_search = None
    read = (await world.get(plan)).json()
    assert outcomes(read) == [CREATED, ("refused", DATABASE_UNAVAILABLE_REASON)]


async def test_two_writers_of_one_plans_results_take_turns(world):
    """The second waits for the first on the row, and then adds to what the first wrote."""
    plan = await world.plan()
    key = uuid.UUID(plan["id"])
    created = store.RowResult(store.RowOutcome.CREATED)
    lost = store.RowResult(store.RowOutcome.NOT_KNOWN, LOST_ANSWER_TEXT)
    refused = store.RowResult(store.RowOutcome.REFUSED, "taken")
    async with world.factory() as first, world.factory() as second:
        holds = select(DevicePlan).where(DevicePlan.id == key).with_for_update()
        held = (await first.execute(holds)).scalar_one()
        held.results = {"1": created.stored(), "2": lost.stored()}
        await first.flush()
        writing = asyncio.create_task(store.store_results(second, key, {1: lost, 2: refused}))
        await _until_one_waits_for_the_row(world)
        await first.commit()
        written = await writing
        assert store.results_now(written) == {1: created, 2: refused}
        assert store.outcomes_now(written) == {"created": 1, "refused": 1}


# --- The mark of a step, and the close of a plan whose confirm stopped ------------------------


async def _plan_row(world, plan) -> DevicePlan:
    """The plan as it is committed, read on a connection of its own."""
    async with world.factory() as db:
        query = select(DevicePlan).where(DevicePlan.id == uuid.UUID(plan["id"]))
        return (await db.execute(query)).scalar_one()


@pytest.mark.parametrize("rows", [0, 500])
async def test_the_committed_record_names_the_person_and_the_step_when_a_request_arrives(
    world, rows
):
    plan = (await _from_table(world, rows)).json() if rows else await world.plan()
    seen = []

    async def look(_sent, honest):
        row = await _plan_row(world, plan)
        [(name, step)] = read_steps(row.steps).items()
        seen.append((row.state, row.confirmed_by, row.confirmed_by_name, name, step.end))
        assert step.sent_at == row.confirmed_at <= datetime.now(UTC)
        return honest

    world.inventory.on_import = look
    assert (await world.confirm(plan)).json()["outcomes"] == {"created": plan["devices"]}
    assert seen == [("confirmed", ADMIN, "ada", DEVICES, None)]


async def _stopped_after(world, step: str, name: str) -> dict:
    """A plan of two devices whose confirm marked `step`, whose time is over."""
    world.model.answer = {"devices": [device(f"{name}-{n}", ip="10.0.0.1") for n in "ab"]}
    plan = await world.plan(name)
    async with world.factory() as db:
        key = uuid.UUID(plan["id"])
        assert await store.mark_confirmed(db, key, ADMIN, "ada", step, seconds=0) is not None
    return plan


async def _marks(world, plan) -> float | None:
    async with world.factory() as db:
        return await store.mark_step(db, uuid.UUID(plan["id"]), DEVICES, seconds=30)


NEVER_SENT = {"not_tried": 2}


async def _one_of_them_won(world, plan, deadline) -> bool:
    """Whether the mark won, after judging that the close then did nothing, or else that the
    mark did nothing."""
    row, read = await _plan_row(world, plan), (await world.get(plan)).json()
    if deadline is not None:
        assert (row.state, list(row.steps), row.results) == ("confirmed", ["first", DEVICES], None)
        assert row.steps["first"]["outcome"] is None
        assert (read["state"], read["outcomes"]) == ("confirmed", {})
        return True
    assert (row.state, list(row.steps)) == ("done", ["first"])
    assert row.steps["first"]["outcome"] == Outcome.NOT_KNOWN.value
    assert (read["state"], read["outcomes"]) == ("done", NEVER_SENT)
    return False


async def _until_one_waits_for_the_row(world) -> None:
    waiting = text(
        "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
        "AND query LIKE '%device_plans%' AND datname = current_database()"
    )
    async with world.factory() as db, asyncio.timeout(10):
        while not await db.scalar(waiting):
            # Without this a transaction sees pg_stat_activity as its first read found it.
            await db.execute(text("SELECT pg_stat_clear_snapshot()"))
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("first", ["mark", "close"])
async def test_of_a_mark_and_a_close_the_one_that_holds_the_row_wins(world, first):
    """The second has read the plan as it was before, waits for the row, and then sees that it
    lost."""
    plan = await _stopped_after(world, "first", "o")
    key, holds, let_go = uuid.UUID(plan["id"]), asyncio.Event(), asyncio.Event()

    def committed_late(db):
        """`db`, whose commit after a write waits until the other is at the row."""
        commit, execute, wrote = db.commit, db.execute, []

        async def noted(statement, *args, **kwargs):
            wrote.append(not statement.is_select or statement._for_update_arg is not None)
            return await execute(statement, *args, **kwargs)

        async def late():
            if any(wrote):
                await db.flush()
                holds.set()
                await let_go.wait()
            await commit()

        db.execute, db.commit = noted, late
        return db

    async def mark(slowly: bool):
        async with world.factory() as db:
            db = committed_late(db) if slowly else db
            return await store.mark_step(db, key, DEVICES, seconds=30)

    async def close(slowly: bool):
        async with world.factory() as db:
            seen = (await db.execute(select(DevicePlan).where(DevicePlan.id == key))).scalar_one()
            return await store.close_if_stopped(committed_late(db) if slowly else db, seen)

    marking = asyncio.create_task(mark(True)) if first == "mark" else None
    closing = asyncio.create_task(close(True)) if first == "close" else None
    await asyncio.wait_for(holds.wait(), 10)
    marking = marking or asyncio.create_task(mark(False))
    closing = closing or asyncio.create_task(close(False))
    await _until_one_waits_for_the_row(world)
    let_go.set()
    deadline, seen = await asyncio.gather(marking, closing)
    assert seen.state == ("confirmed" if first == "mark" else "done")
    assert await _one_of_them_won(world, plan, deadline) is (first == "mark")


async def test_a_mark_and_a_close_at_the_same_moment_exclude_each_other(world):
    """The confirm goes on to its next step just as a reader finds that the last one's time is
    over. The one that lost the last round starts earlier in the next, so that the two keep
    meeting, on a host of any speed."""
    marks_won, ahead = 0, 0.0
    for number in range(ROUNDS):
        plan = await _stopped_after(world, "first", f"r{number}")

        async def after(seconds, work):
            await asyncio.sleep(seconds)
            return await work

        marking = after(max(ahead, 0), _marks(world, plan))
        deadline, read = await asyncio.gather(marking, after(max(-ahead, 0), world.get(plan)))
        won = await _one_of_them_won(world, plan, deadline)
        assert read.status_code == 200
        if not won:
            # A later mark finds the plan closed as well.
            assert await _marks(world, plan) is None
        marks_won += won
        ahead += 0.0005 if won else -0.0005
    assert not world.inventory.writes
    assert 0 < marks_won < ROUNDS, "both have to win sometimes for this to prove anything"


async def test_what_is_recorded_while_a_mark_waits_for_the_row_is_kept(world):
    """A mark writes the whole record, so it reads it under the row lock: another step that was
    marked, and an end that was stored, are still on it, and the same step is marked once."""
    plan = await _stopped_after(world, "first", "w")
    key, done = uuid.UUID(plan["id"]), store.StepEnd(Outcome.DONE, ids={"a": "1"})

    async def mark(step):
        async with world.factory() as db:
            return await store.mark_step(db, key, step, seconds=30)

    async with world.factory() as db:
        held = (await db.execute(select(DevicePlan).with_for_update())).scalar_one()
        marking = [asyncio.create_task(mark("group:2"))]
        await _until_one_waits_for_the_row(world)
        now = datetime.now(UTC)
        steps = read_steps(held.steps)
        steps["first"] = Step(steps["first"].sent_at, steps["first"].runs_until, done)
        steps["group:1"] = Step(now, now + timedelta(seconds=30))
        held.steps = stored_steps(steps)
        await db.commit()
    assert await marking[0] is not None
    recorded = read_steps((await _plan_row(world, plan)).steps)
    assert list(recorded) == ["first", "group:1", "group:2"]
    assert recorded["first"].end == done

    for number in range(ROUNDS // 2):
        twice = await asyncio.gather(*(mark(f"members:{number}") for _ in range(2)))
        assert twice.count(None) == 1, "one step, marked twice, would be sent twice"


async def test_readers_of_a_stopped_plan_at_the_same_moment_say_the_same(world):
    for number in range(ROUNDS // 4):
        plan = await _stopped_after(world, DEVICES, f"s{number}")
        reads = await asyncio.gather(*(world.get(plan, p) for p in (ADMIN, OTHER_ADMIN, ADMIN)))
        lost = ("not_known", LOST_ANSWER_TEXT)
        assert [outcomes(resp.json()) for resp in reads] == [[lost, lost]] * 3
        listed = (await world.client.get("/admin/plans", headers=headers())).json()["items"][0]
        assert (listed["id"], listed["outcomes"]) == (plan["id"], {"not_known": 2})


async def test_a_reader_of_a_plan_that_is_being_written_waits_for_nobody(world):
    """It asks whether the time is over before it asks for the row."""
    plan, states = await world.plan(), []

    async def look(_sent, honest):
        async with world.factory() as db:
            await db.execute(select(DevicePlan.id).with_for_update())
            async with asyncio.timeout(5):
                states.append((await world.get(plan)).json()["state"])
                listed = await world.client.get("/admin/plans", headers=headers())
                states.append(listed.json()["items"][0]["state"])
        return honest

    world.inventory.on_import = look
    assert (await world.confirm(plan)).json()["outcomes"] == {"created": 2}
    assert states == ["confirmed", "confirmed"]


async def test_results_and_a_close_at_the_same_moment_keep_what_is_known(world):
    """The answer of the last step arrives just as its time is over."""
    world.inventory.on_list = world.inventory.on_search = lambda *_: httpx.Response(500)
    known = {n: store.RowResult(store.RowOutcome.CREATED) for n in (1, 2)}
    for number in range(ROUNDS):
        plan = await _stopped_after(world, DEVICES, f"k{number}")

        async def answered():
            async with world.factory() as db:
                ends = {DEVICES: store.StepEnd(Outcome.DONE)}
                await store.store_results(db, uuid.UUID(plan["id"]), known, ends=ends)

        both = [answered(), world.get(plan)]
        await asyncio.gather(*(both if number % 2 else reversed(both)))
        row = await _plan_row(world, plan)
        assert (row.state, row.outcome_counts) == ("done", {"created": 2})
        assert row.steps[DEVICES]["outcome"] == Outcome.DONE.value


async def test_the_list_is_newest_first_and_pages(world):
    plans = [await world.plan() for _ in range(3)]
    await world.confirm(plans[1])

    async def ids(person=ADMIN, **params):
        resp = await world.client.get("/admin/plans", params=params, headers=headers(person=person))
        return [item["id"] for item in resp.json()["items"]]

    newest = [plan["id"] for plan in reversed(plans)]
    assert await ids() == newest
    assert await ids(skip=1, limit=1) == newest[1:2]
    assert await ids(OTHER_ADMIN) == [plans[1]["id"]]


# --- Plans from a table ------------------------------------------------------------------


async def _from_table(world, rows: int = 2, start: str = "t", **parts):
    lines = "".join(f"{start}-{n:03},10.0.{n // 250}.{n % 250}\n" for n in range(rows))
    parts = {"header_line": "1", "mapping": mapped(1, ip=2), **parts}
    return await world.client.post("/admin/plans/table", **form(f"name,ip\n{lines}", **parts))


async def test_two_confirms_of_one_table_at_the_same_moment_send_one_import(world):
    async def slowly(_sent, honest):
        await asyncio.sleep(0.001)
        return honest

    world.inventory.on_import = slowly
    for number in range(ROUNDS):
        made = await _from_table(world, 500 if number == 0 else 2, f"r{number}")
        plan = made.json()
        answers = await asyncio.gather(*(world.confirm(plan) for _ in range(2)))
        assert [resp.status_code for resp in answers] == [200, 200]
        assert len(world.inventory.writes) == number + 1
        assert (await world.get(plan)).json()["outcomes"] == {"created": plan["devices"]}


async def test_a_plan_of_500_rows_reads_back_exactly_as_it_was_shown(world):
    plan = (await _from_table(world, 500)).json()
    assert (await world.get(plan)).json() == plan
    done = (await world.confirm(plan)).json()
    assert done["outcomes"] == {"created": 500} and done["fingerprint"] == plan["fingerprint"]


@pytest.mark.parametrize("asks_the_model", [True, False])
async def test_no_connection_is_held_while_a_table_is_read_mapped_and_checked(
    world, monkeypatch, asks_the_model
):
    monkeypatch.setattr(settings, "ai_daily_token_quota", 10**9)
    world.model.answer = {**mapped(1, ip=2), "explanation": "x"}
    held: dict[str, set[int]] = {}

    def seen(what):
        held.setdefault(what, set()).add(world.held())

    async def before():
        seen("template")

    async def during():
        seen("model")

    async def on_a_thread(func, *args):
        seen(func.__name__)
        return func(*args)

    def check(_sent, honest):
        seen("check")
        return honest

    world.inventory.before_template = before
    world.model.during = during
    world.inventory.on_rehearsal = check
    monkeypatch.setattr(device_plan_table_flow, "run_bulk_work", on_a_thread)
    resp = await _from_table(world, **({"mapping": None} if asks_the_model else {}))
    assert resp.status_code == 201
    waits = {"read_table", "template", "shown_columns", "table_rows", "check"}
    waits |= {"model"} if asks_the_model else set()
    assert held == {what: {0} for what in waits}


async def test_the_rest_of_a_plan_is_made_again_beside_its_confirm(world):
    """`again` waits for nobody: during the import it is refused, and after it the new plan
    holds the row that was left, once."""
    world.inventory.store("t-001", OTHER_ADMIN)
    plan = (await _from_table(world)).json()
    sent, answer_now = asyncio.Event(), asyncio.Event()

    async def held_import(_sent, honest):
        sent.set()
        await answer_now.wait()
        return honest

    async def again():
        return await world.client.post(f"/admin/plans/{plan['id']}/again", headers=headers())

    world.inventory.on_import = held_import
    confirming = asyncio.create_task(world.confirm(plan))
    await asyncio.wait_for(sent.wait(), 10)
    early = await again()
    assert (early.status_code, early.json()["detail"]["code"]) == (409, "plan_not_finished")
    answer_now.set()
    assert (await confirming).json()["outcomes"] == {"created": 1, "not_tried": 1}
    late = (await again()).json()
    assert [row["name"] for row in late["rows"]] == ["t-001"]
    assert late["source_table"] == plan["source_table"]
    assert len(world.inventory.writes) == 1


async def test_the_list_never_reads_the_rows_or_the_results(world):
    plan = (await _from_table(world)).json()
    await world.confirm(plan)
    statements = []
    async with world.factory() as db:
        engine = db.get_bind()
        event.listen(engine, "before_cursor_execute", lambda *args: statements.append(args[2]))
        [stored], total = await store.page(db, ADMIN, skip=0, limit=100)
        with pytest.raises(InvalidRequestError, match="raiseload"):
            _ = stored.rows
    assert total == 1 and store.outcomes_now(stored) == {"created": 2}
    read = " ".join(statements)
    unread = ("rows", "results", "fields", "source_table", "explanation", "masked_lines", "steps")
    for column in unread:
        assert f"device_plans.{column}" not in read, column


# --- The migration -------------------------------------------------------------------------


def _migration(name: str):
    versions = Path(__file__).resolve().parents[1] / "migrations/versions"
    [path] = versions.glob(f"*_{name}.py")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module._schema, module._table = None, "device_plans"
    return module


async def _run(world, step) -> None:
    def on(connection):
        with Operations.context(MigrationContext.configure(connection)):
            step()

    async with world.factory() as db:
        await (await db.connection()).run_sync(on)
        await db.commit()


async def _is_refused_beside_a_confirm(world, plan, migration) -> None:
    """The way back of a migration counts the confirmed plans and then deletes the open ones. A
    confirm that commits after it began is waited for, and then refuses it."""
    async with world.factory() as db:
        confirmed = update(DevicePlan).values(state="confirmed")
        await db.execute(confirmed.where(DevicePlan.id == uuid.UUID(plan["id"])))
        going_back = asyncio.create_task(_run(world, migration.downgrade))
        await _until_one_waits_for_the_row(world)
        await db.commit()
    with pytest.raises(RuntimeError, match=r"^1 confirmed plan\(s\) in device_plans"):
        await going_back
    assert (await _plan_row(world, plan)).state == "confirmed"


OUTCOMES = ("created", "refused", "not_known", "not_tried", "changed_existing")


async def test_the_migration_keeps_every_stored_plan_and_counts_it(world):
    """The downgrade gives the table as main had it; the plans are written into that with the
    fingerprint main stored, and the upgrade runs on them."""
    migration = _migration("device_plans_from_a_table")
    await _run(world, migration.downgrade)
    now, ids = datetime.now(UTC), {}
    kinds = {
        "open": ("open", None, None),
        "stopped": ("confirmed", now - timedelta(days=9), None),
        "running": ("confirmed", now, None),
        "empty": ("done", now, {}),
        "done": (
            "done",
            now,
            {
                str(n): {"outcome": outcome, "reason": None, "rejected_with": None}
                for n, outcome in enumerate([*OUTCOMES, "created"], start=1)
            },
        ),
    }
    insert = text(
        "INSERT INTO device_plans (id, person_id, person_name, template_id, template_name, "
        "template_updated_at, topology_type, fields, rows, explanation, masked_lines, "
        "fingerprint, state, confirmed_by, confirmed_by_name, confirmed_at, results) VALUES "
        "(:id, :person, 'ada', :template_id, :template_name, :template_updated_at, "
        ":topology_type, CAST(:fields AS json), CAST(:rows AS json), '', "
        "CAST(:masked_lines AS json), :fingerprint, :state, :person, 'ada', :at, "
        "CAST(:results AS json))"
    )
    async with world.factory() as db:
        for kind, (state, at, ended) in kinds.items():
            ids[kind] = uuid.uuid4()
            stored = {
                key: json.dumps(value) if key in ("fields", "rows", "masked_lines") else value
                for key, value in FROM_A_TEXT.items()
                if key != "from_plan_id"
            }
            stored["template_id"] = uuid.UUID(stored["template_id"])
            stored |= {"id": ids[kind], "person": ADMIN, "state": state, "at": at}
            stored |= {"fingerprint": FROM_A_TEXT_FINGERPRINT}
            stored |= {"results": None if ended is None else json.dumps(ended)}
            await db.execute(insert, stored)
        await db.commit()
        before = await db.execute(text("SELECT id, rows::text, results::text FROM device_plans"))
        before = {row.id: tuple(row) for row in before}
    await _run(world, migration.upgrade)
    async with world.factory() as db:
        after = await db.execute(text("SELECT id, rows::text, results::text FROM device_plans"))
        assert {row.id: tuple(row) for row in after} == before
        stored = {plan.id: plan for plan in (await db.execute(select(DevicePlan))).scalars()}
    for plan in stored.values():
        assert (plan.device_count, plan.refused_count, plan.looked_up_to) == (3, 1, 0)
        assert plan.source_table is None
    counts = {kind: stored[key].outcome_counts for kind, key in ids.items()}
    assert counts["done"] == dict.fromkeys(OUTCOMES, 1) | {"created": 2}
    assert (counts["empty"], counts["open"], counts["running"]) == ({}, None, None)
    resp = await world.client.get("/admin/plans", headers=headers())
    listed = {item["id"]: item for item in resp.json()["items"]}
    assert listed[str(ids["stopped"])]["outcomes"] == {"not_known": 2, "not_tried": 1}
    assert listed[str(ids["done"])]["outcomes"] == counts["done"]
    # The open plan is confirmed by the fingerprint it was stored with.
    plan = {"id": str(ids["open"]), "fingerprint": FROM_A_TEXT_FINGERPRINT}
    done = await world.confirm(plan)
    assert done.status_code == 200, done.text
    assert done.json()["outcomes"] == {"created": 2, "not_tried": 1}
    assert "source_table" not in done.json()


async def _rows_as_text(world) -> dict:
    """Every stored plan, each column as PostgreSQL writes it, but for `steps`."""
    async with world.factory() as db:
        query = text(
            "SELECT id, to_jsonb(p) - 'steps' AS everything, rows::text FROM device_plans p"
        )
        return {row.id: tuple(row) for row in await db.execute(query)}


async def test_plans_confirmed_before_steps_were_recorded_read_as_they_did(world):
    """A plan from a text and one from a table, in each state a plan can be in, written without
    the column; then the upgrade, the downgrade, and the upgrade again."""
    now = datetime.now(UTC)
    limit = timedelta(seconds=store.IMPORT_TIMEOUT_SECONDS)
    confirmed = {"state": "confirmed", "confirmed_by": ADMIN, "confirmed_by_name": "ada"}
    made: dict[str, dict] = {}
    for kind in ("text", "table"):
        for state in ("open", "inside", "past", "done"):
            mark = f"{kind}-{state}"
            if kind == "table":
                plan = (await _from_table(world, 2, mark)).json()
            else:
                names = [device(f"{mark}-{n}", ip="10.0.0.1") for n in "ab"]
                world.model.answer = {"devices": names}
                plan = await world.plan(mark)
            made[mark] = plan
            if state == "done":
                made[mark] = (await world.confirm(plan)).json()
            elif state != "open":
                age = limit + timedelta(seconds=5 if state == "past" else -20)
                await _set(world, plan, **confirmed, confirmed_at=now - age)
                world.inventory.store(plan["rows"][0]["name"])
    migration = _migration("device_plans_record_their_steps")
    await _run(world, migration.downgrade)
    before = await _rows_as_text(world)
    for step in (migration.upgrade, migration.downgrade, migration.upgrade):
        await _run(world, step)
        assert await _rows_as_text(world) == before
    writes = len(world.inventory.writes)
    for mark, plan in made.items():
        assert (await _plan_row(world, plan)).steps is None
        read = (await world.get(plan)).json()
        state = mark.split("-")[1]
        if state in ("open", "done"):
            assert read == plan
        elif state == "inside":
            assert (read["state"], read["outcomes"]) == ("confirmed", {})
            assert (await world.confirm(plan)).json() == read
        else:
            assert (read["state"], read["outcomes"]) == ("done", {"created": 1, "not_known": 1})
            assert read["finished_at"] and (await world.confirm(plan)).json() == read
            assert (await _plan_row(world, plan)).steps is None
        assert len(world.inventory.writes) == writes
    for mark in ("text-open", "table-open"):
        assert (await world.confirm(made[mark])).json()["outcomes"] == {"created": 2}
        assert list((await _plan_row(world, made[mark])).steps) == [DEVICES]


# --- A plan that creates a template (issue #2622) --------------------------------------------

PAST_THE_TEMPLATES_STEP = store.IMPORT_TIMEOUT_SECONDS + flow.SETTLE_DEADLINE_SECONDS + 5


def _template_end(plan) -> tuple:
    made = plan["new_template"]
    return plan["state"], made["result"], made["reason"]


async def test_plans_stored_before_a_plan_could_create_a_template_stay_as_they_were(world):
    """Plans from a text and from a table in each state, with the record of their steps; then
    back to the table before, and forth twice. Going back takes only the plans that table has no
    place for and nobody confirmed, and it refuses, with nothing changed, while a confirmed one
    is stored."""

    def lose(_sent, _honest):
        world.inventory.devices.clear()
        return httpx.ReadTimeout("slow")

    made: dict[str, dict] = {}
    for kind in ("text", "table"):
        for state in ("open", "running", "stopped", "lost", "done"):
            mark = f"{kind}-{state}"
            if kind == "table":
                plan = (await _from_table(world, 2, mark)).json()
            else:
                names = [device(f"{mark}-{n}", ip="10.0.0.1") for n in "ab"]
                world.model.answer = {"devices": names}
                plan = await world.plan(mark)
            made[mark] = plan
            if state in ("running", "stopped"):
                async with world.factory() as db:
                    key = uuid.UUID(plan["id"])
                    assert await store.mark_confirmed(db, key, ADMIN, "ada", DEVICES, seconds=120)
                if state == "stopped":
                    await let_time_pass(world.factory, plan)
            elif state in ("lost", "done"):
                world.inventory.on_import = lose if state == "lost" else None
                assert (await world.confirm(plan)).status_code == 200
    world.model.answer = {"devices": [device("planned", ip="10.0.0.1")]}
    templates = [await world.template_plan(name=f"T{n}") for n in range(2)]
    templates += [await world.plan_of_both(name=f"T{n}") for n in (2, 3)]
    confirmed = templates[1::2]
    for plan in confirmed:
        typed = {"password": TYPED} if plan["rows"] else {}
        assert (await world.confirm_all(plan, passwords=typed)).status_code == 200

    async def kept() -> dict:
        async with world.factory() as db:
            query = text(
                "SELECT id, to_jsonb(p) - 'new_template' AS everything, rows::text, steps::text "
                "FROM device_plans p"
            )
            return {row.id: tuple(row) for row in await db.execute(query)}

    async with world.factory() as db:
        query = select(DevicePlan.id).where(DevicePlan.new_template.is_not(None))
        gone = set((await db.execute(query)).scalars())
    # The plans of both, and the ones their templates were planned in.
    assert gone > {uuid.UUID(plan["id"]) for plan in templates} and len(gone) == 6
    before = {key: row for key, row in (await kept()).items() if key not in gone}
    migration = _migration("device_plans_create_a_template")
    everything = await kept()
    with pytest.raises(RuntimeError, match=r"^2 confirmed plan\(s\) in device_plans"):
        await _run(world, migration.downgrade)
    assert await kept() == everything
    for plan in confirmed:
        assert (await world.get(plan)).json()["new_template"]["result"] == "created"
    async with world.factory() as db:
        ids = [uuid.UUID(plan["id"]) for plan in confirmed]
        await db.execute(delete(DevicePlan).where(DevicePlan.id.in_(ids)))
        await db.commit()
    for step in (migration.downgrade, migration.upgrade) * 2:
        await _run(world, step)
        assert await kept() == before
    assert len(before) == len(made)
    for mark, plan in made.items():
        read, state = (await world.get(plan)).json(), mark.split("-")[1]
        assert "new_template" not in read and "creates_template" not in read
        ends = {"open": {}, "running": {}, "done": {"created": 2}}.get(state, {"not_known": 2})
        states = {"open": "open", "running": "confirmed"}
        assert (read["state"], read["outcomes"]) == (states.get(state, "done"), ends), mark
        if state == "open":
            assert read == plan
            assert (await world.confirm(plan)).json()["outcomes"] == {"created": 2}


async def test_a_template_confirmed_while_its_migration_goes_back_is_not_deleted(world):
    plan = await _plan_of_both(world, "late")
    migration = _migration("device_plans_create_a_template")
    await _is_refused_beside_a_confirm(world, plan, migration)


async def test_a_plan_is_on_a_stored_template_or_creates_its_own(world):
    """The table itself asks for exactly one of the two."""
    stored, new = await world.plan(), await world.template_plan()
    for plan, values in (
        (stored, {"template_id": None}),
        (stored, {"new_template": {"name": "x"}}),
        (new, {"template_id": uuid.uuid4()}),
        (new, {"new_template": None}),
    ):
        with pytest.raises(IntegrityError):
            await _set(world, plan, **values)


async def test_two_confirms_of_a_template_at_the_same_moment_send_one_import(world):
    async def slowly(_row, honest):
        await asyncio.sleep(0.001)
        return honest

    world.inventory.on_template_import = slowly
    for number in range(ROUNDS):
        plan = await world.template_plan(name=f"r{number}")
        answers = await asyncio.gather(*(world.confirm_template(plan) for _ in range(2)))
        assert [resp.status_code for resp in answers] == [200, 200]
        assert {resp.json()["state"] for resp in answers} <= {"confirmed", "done"}
        assert len(world.inventory.template_writes) == number + 1
        assert _template_end((await world.get(plan)).json()) == ("done", "created", None)


async def test_the_record_names_the_person_and_the_template_when_its_request_arrives(world):
    """Read on a second connection, so it is committed."""
    plan, seen = await world.template_plan(), []

    async def look(_row, honest):
        row = await _plan_row(world, plan)
        [(name, step)] = read_steps(row.steps).items()
        seen.append((row.state, row.confirmed_by, row.confirmed_by_name, name, step.end))
        assert step.sent_at == row.confirmed_at <= datetime.now(UTC)
        return honest

    world.inventory.on_template_import = look
    assert (await world.confirm_template(plan)).status_code == 200
    assert seen == [("confirmed", ADMIN, "ada", TEMPLATE, None)]


async def test_no_connection_is_held_while_a_template_is_planned_and_written(world):
    held: dict[str, set[int]] = {"check": set(), "write": set(), "read": set()}

    def seen(what, answer=None):
        def look(_sent, honest):
            held[what].add(world.held())
            return answer or honest

        return look

    world.inventory.on_template_rehearsal = seen("check")
    world.inventory.on_template_import = seen("write", httpx.ReadTimeout("slow"))
    world.inventory.on_templates = seen("read", httpx.Response(500))
    plan = await world.template_plan()
    assert _template_end((await world.confirm_template(plan)).json())[1] == "not_known"
    assert _template_end((await world.get(plan)).json())[1] == "not_known"
    assert held == {"check": {0}, "write": {0}, "read": {0}}


@pytest.mark.parametrize("reader_knows", [True, False])
@pytest.mark.parametrize("moment", ["before the answer", "before the read-back"])
async def test_a_reader_and_the_confirm_of_a_template_end_in_either_order(
    world, moment, reader_knows
):
    """The reader closes the plan, whose time is over by the database's clock, while the confirm
    is still at it. What either knows stays."""
    plan, read = await world.template_plan(), []

    async def reader():
        await let_time_pass(world.factory, plan, PAST_THE_TEMPLATES_STEP)
        before = world.inventory.on_templates
        world.inventory.on_templates = None if reader_knows else lambda *_: httpx.Response(500)
        read.append(_template_end((await world.get(plan)).json()))
        world.inventory.on_templates = before

    async def answered(_row, honest):
        if moment == "before the answer":
            await reader()
        return honest

    look_for_template = flow._look_for_template

    async def look(stored, person):
        # The confirm's own look, and not the reader's.
        if moment == "before the read-back" and not read:
            read.append(None)
            await reader()
        return await look_for_template(stored, person)

    world.inventory.on_template_import = answered
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(flow, "_look_for_template", look)
        done = (await world.confirm_template(plan)).json()
    assert _template_end(done) == ("done", "created", None)
    assert (await world.get(plan)).json() == done
    assert done["new_template"]["template_id"]
    at_the_answer = ("done", "not_known", LOST_TEMPLATE_TEXT)
    unread = at_the_answer if moment == "before the answer" else None
    if reader_knows:
        assert read[-1] == ("done", "created", None)
    elif unread:
        assert read[-1] == unread
    else:
        assert read[-1] == ("done", "created", TEMPLATE_UNREAD_TEXT)


async def test_a_template_of_every_kind_of_value_reads_back_as_it_was_shown(world):
    fields = [
        given_field("n", "number", default=2**53 + 1),
        given_field("m", "number", default=1e300),
        given_field("s", default="caf\u00e9 \U0001f98c\u200b a\x00b"),
        given_field("p", "password", required=True),
    ]
    plan = await world.template_plan(sections=[{"name": "A", "fields": fields}])
    assert (await world.get(plan)).json() == plan
    assert _template_end((await world.confirm_template(plan)).json()) == ("done", "created", None)


# --- A plan that creates a template and devices on it (issue #2622) ----------------------------


async def _plan_of_both(world, mark: str) -> dict:
    """A template and two devices on it, whose names nobody else uses."""
    names = [f"{mark}-{n}" for n in "ab"]
    world.model.answer = {"devices": [device(name, ip="10.0.0.1") for name in names]}
    return await world.plan_of_both(mark, name=f"T {mark}")


def _sent(world) -> tuple[int, int]:
    return len(world.inventory.template_writes), len(world.inventory.writes)


async def test_two_confirms_of_both_at_the_same_moment_send_each_request_once(world):
    async def slowly(_row, honest):
        await asyncio.sleep(0.001)
        return honest

    world.inventory.on_template_import = world.inventory.on_import = slowly
    for number in range(ROUNDS):
        plan = await _plan_of_both(world, f"r{number}")
        answers = await asyncio.gather(*(world.confirm_all(plan) for _ in range(2)))
        assert [resp.status_code for resp in answers] == [200, 200]
        assert {resp.json()["state"] for resp in answers} <= {"confirmed", "done"}
        assert _sent(world) == (number + 1, number + 1)
        final = (await world.get(plan)).json()
        assert _template_end(final) == ("done", "created", None)
        assert outcomes(final) == [CREATED, CREATED]


async def test_the_record_names_each_step_of_both_when_its_request_arrives(world):
    """Read on a second connection, so it is committed. With the devices' step the id of the
    template they go on is on record."""
    plan, seen = await _plan_of_both(world, "x"), []

    async def look(_row, honest):
        row = await _plan_row(world, plan)
        steps = read_steps(row.steps)
        ids = [step.end and dict(step.end.ids) for step in steps.values()]
        seen.append((row.state, row.confirmed_by, row.confirmed_by_name, list(steps), ids))
        assert steps[TEMPLATE].sent_at == row.confirmed_at
        assert sorted(s.sent_at for s in steps.values()) == [s.sent_at for s in steps.values()]
        return honest

    world.inventory.on_template_import = world.inventory.on_import = look
    done = (await world.confirm_all(plan)).json()
    made = {"template": done["new_template"]["template_id"]}
    who = ("confirmed", ADMIN, "ada")
    assert seen == [(*who, [TEMPLATE], [None]), (*who, [TEMPLATE, DEVICES], [made, None])]


@pytest.mark.parametrize("by", ["a text", "a table", "a table the model maps"])
async def test_no_connection_is_held_while_devices_go_on_a_planned_template(world, monkeypatch, by):
    """In each wait of the draft, the refinement, the confirm, its settling, and the rest."""
    monkeypatch.setattr(settings, "ai_daily_token_quota", 10**9)
    held: dict[str, set[int]] = {}

    def seen(what, answer=None):
        def look(*args):
            held.setdefault(what, set()).add(world.held())
            return answer or (args[1] if len(args) == 2 else None)

        return look

    async def during():
        seen("model")()

    async def on_a_thread(func, *args):
        seen("thread")()
        return func(*args)

    monkeypatch.setattr(device_plan_table_flow, "run_bulk_work", on_a_thread)
    world.model.during = during
    world.inventory.on_template_rehearsal = seen("check")
    world.inventory.on_template_import = seen("template")
    world.inventory.on_import = seen("devices", httpx.ReadTimeout("slow"))
    world.inventory.on_templates = seen("read back")
    world.inventory.on_list = world.inventory.on_search = seen("search", httpx.Response(500))
    # The third row is refused by the rehearsal, so there is a rest to plan again.
    base = await world.template_plan()
    if by == "a text":
        rows = [device("a", ip="1"), device("b", ip="2"), device("c")]
        world.model.answer = {"devices": rows}
        plan = (await world.draft_on(base)).json()
        path = f"/admin/plans/{plan['id']}/refine"
        refined = await world.client.post(path, json={"remark": "x"}, headers=headers())
        assert refined.status_code == 201
    else:
        world.model.answer = {**mapped(1, ip=2), "explanation": "x"}
        mapping = mapped(1, ip=2) if by == "a table" else None
        parts = {"plan_id": base["id"], "header_line": "1", "mapping": mapping}
        table = "name,ip\na,1\nb,2\nc,\n"
        shown = columns_form(table, plan_id=base["id"])
        columns = await world.client.post("/admin/plans/table/columns", **shown)
        assert columns.json()["rows"] == 3
        made = await world.client.post("/admin/plans/table", **form(table, **parts))
        plan = made.json()
    assert (plan["devices"], plan["refused"]) == (3, 1)
    done = (await world.confirm_all(plan)).json()
    assert done["outcomes"] == {"not_known": 2, "not_tried": 1}
    assert (await world.get(plan)).json()["outcomes"] == done["outcomes"]
    assert (await world.again(plan)).status_code == 201
    waits = {"check", "template", "read back", "devices", "search"}
    waits |= {"model"} if by != "a table" else set()
    waits |= {"thread"} if by != "a text" else set()
    assert held == {what: {0} for what in waits}


async def test_many_drafts_on_planned_templates_leave_the_pool_to_others(world, monkeypatch):
    monkeypatch.setattr(settings, "ai_daily_token_quota", 10**9)
    bases = [await world.template_plan(name=f"T{n}") for n in range(20)]
    everyone_asked, let_go = asyncio.Event(), asyncio.Event()

    async def wait():
        if len(world.model.calls) == len(bases):
            everyone_asked.set()
        await let_go.wait()

    world.model.during = wait
    drafts = [asyncio.create_task(world.draft_on(base)) for base in bases]
    await asyncio.wait_for(everyone_asked.wait(), 30)
    quota = await asyncio.wait_for(world.client.get("/quota", headers=headers()), 5)
    assert quota.status_code == 200
    let_go.set()
    assert {resp.status_code for resp in await asyncio.gather(*drafts)} == {201}


async def test_a_reader_beside_the_second_mark_of_a_confirm_excludes_it_or_waits(world):
    """The template took all of its time, and a reader comes by just as the confirm goes on to
    the devices. Either they are sent and the reader sees a plan that is being written, or the
    reader closes it and they are never sent: what it was told stays true."""
    sent_won, ahead = 0, 0.0
    mark = store.mark_step
    for number in range(ROUNDS):
        plan, early = await _plan_of_both(world, f"m{number}"), []

        async def after(seconds, work):
            await asyncio.sleep(seconds)
            return await work

        async def beside_a_reader(*args, **kwargs):
            await let_time_pass(world.factory, plan, PAST_THE_TEMPLATES_STEP)
            reading = after(max(-ahead, 0), world.get(plan, OTHER_ADMIN))
            deadline, read = await asyncio.gather(
                after(max(ahead, 0), mark(*args, **kwargs)), reading
            )
            early.append(read.json())
            return deadline

        writes = len(world.inventory.writes)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(store, "mark_step", beside_a_reader)
            done = (await world.confirm_all(plan)).json()
        was_sent = len(world.inventory.writes) - writes
        expected = [CREATED] * 2 if was_sent else [("not_tried", NOT_REACHED_TEXT)] * 2
        assert was_sent in (0, 1) and outcomes(done) == expected
        [read] = early
        assert read["state"] == ("confirmed" if was_sent else "done")
        assert was_sent or {**read, "mine": True} == done
        assert (await world.get(plan)).json() == done
        assert _template_end(done) == ("done", "created", None) and done["finished_at"]
        sent_won += was_sent
        ahead += 0.0005 if was_sent else -0.0005
    assert len(world.inventory.template_writes) == ROUNDS
    assert 0 < sent_won < ROUNDS, "both have to win sometimes for this to prove anything"


@pytest.mark.parametrize("rows", [2, 500])
async def test_a_plan_of_both_reads_back_exactly_as_it_was_shown(world, rows):
    base = await world.template_plan()
    lines = "".join(f"t-{n:03},10.0.{n // 250}.{n % 250}\n" for n in range(rows))
    parts = {"plan_id": base["id"], "header_line": "1", "mapping": mapped(1, ip=2)}
    made = await world.client.post("/admin/plans/table", **form(f"name,ip\n{lines}", **parts))
    plan = made.json()
    assert plan["devices"] == rows and (await world.get(plan)).json() == plan
    done = (await world.confirm_all(plan)).json()
    assert done["outcomes"] == {"created": rows} and done["fingerprint"] == plan["fingerprint"]
    assert _stored_rows(done) == _stored_rows(plan) and _sent(world) == (1, 1)
