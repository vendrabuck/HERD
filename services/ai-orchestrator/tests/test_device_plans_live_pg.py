"""Postgres-live proofs of the device plans (ADR 0020, issues #2592, #2608): one plan is written
once however many confirm it at the same moment, a reader that settles a plan and the
confirm that wrote it can end in either order, a stored plan reads back exactly as it was
shown, and no pooled connection is held while the model or inventory is waited for. The
same holds for a plan of 500 rows from a table, and the migration that made
room for tables leaves the plans stored before it as they were, with the counts the list reads.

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
from app.services import device_plan_store as store
from app.services import device_plan_table_flow
from app.services.device_plan_results import (
    DATABASE_UNAVAILABLE_REASON,
    LOST_ANSWER_TEXT,
    NOT_LOOKED_UP_TEXT,
)
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target, scratch_schema
from sqlalchemy import event, select, text, update
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._plan_world import (
    ADMIN,
    FROM_A_TEXT,
    FROM_A_TEXT_FINGERPRINT,
    OTHER_ADMIN,
    TYPED,
    device,
    headers,
    make_world,
    outcomes,
)
from tests._tables import form, mapped

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")

POOL_SIZE = 3
# Plans confirmed twice at the same moment.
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
    ago = datetime.now(UTC) - timedelta(seconds=store.IMPORT_TIMEOUT_SECONDS + 5)
    await _set(world, plan, confirmed_at=ago)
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
    async with world.factory() as first, world.factory() as second, world.factory() as other:
        holds = select(DevicePlan).where(DevicePlan.id == key).with_for_update()
        held = (await first.execute(holds)).scalar_one()
        held.results = {"1": created.stored(), "2": lost.stored()}
        await first.flush()
        writing = asyncio.create_task(store.store_results(second, key, {1: lost, 2: refused}))
        waiting = text(
            "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
            "AND query LIKE '%device_plans%' AND datname = current_database()"
        )
        async with asyncio.timeout(10):
            while not await other.scalar(waiting):
                await asyncio.sleep(0.01)
        await first.commit()
        written = await writing
        assert store.results_now(written) == {1: created, 2: refused}
        assert store.outcomes_now(written) == {"created": 1, "refused": 1}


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
    parts = {"mapping": mapped(1, ip=2), **parts}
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
    asks = {"mapping": None, "header_line": "1"} if asks_the_model else {}
    resp = await _from_table(world, **asks)
    assert resp.status_code == 201
    waits = {"read_table", "template", "shown_columns", "table_rows", "source_table", "check"}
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
    for column in ("rows", "results", "fields", "source_table", "explanation", "masked_lines"):
        assert f"device_plans.{column}" not in read, column


# --- The migration -------------------------------------------------------------------------


def _migration():
    versions = Path(__file__).resolve().parents[1] / "migrations/versions"
    [path] = versions.glob("*_device_plans_from_a_table.py")
    spec = importlib.util.spec_from_file_location("device_plans_from_a_table", path)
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


OUTCOMES = ("created", "refused", "not_known", "not_tried", "changed_existing")


async def test_the_migration_keeps_every_stored_plan_and_counts_it(world):
    """The downgrade gives the table as main had it; the plans are written into that with the
    fingerprint main stored, and the upgrade runs on them."""
    migration = _migration()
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
