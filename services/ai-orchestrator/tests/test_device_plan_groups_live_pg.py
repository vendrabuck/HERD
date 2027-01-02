"""Postgres-live proofs of the device groups of a plan (ADR 0020, issue #2622): two confirms at
the same moment send each request once; a reader that closes the plan beside the mark of any
step of the groups excludes that step or waits for it; no pooled connection is held while
inventory is waited for; and the migration that made room for groups leaves every plan stored
before it as it was, and never deletes a confirmed plan on the way back.

The world is the one of `test_device_plans_live_pg.py`: the routes as they are, each request with
a session of its own from a small pool, in a scratch schema.

Env contract identical to the other live suites (HERD_TEST_PG_DSN,
HERD_TEST_PG_REQUIRED).
"""

from __future__ import annotations

import asyncio
import uuid

import httpx
import pytest
import respx
from app.database import Base, get_db
from app.main import app
from app.models.device_plan import DevicePlan
from app.services import device_plan_groups as groups
from app.services import device_plan_store as store
from app.services.device_plan_steps import read_steps
from herd_common.pg_live_suite import assert_connected_schema, pg_live_target, scratch_schema
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests._plan_world import (
    ADMIN,
    OTHER_ADMIN,
    TYPED,
    device,
    headers,
    let_time_pass,
    make_world,
    outcomes,
)
from tests.test_device_plans_live_pg import _is_refused_beside_a_confirm, _migration, _run

_PG = pg_live_target()
PG_DSN = _PG.dsn

pytestmark = pytest.mark.skipif(_PG.skip_reason is not None, reason=_PG.skip_reason or "")

ROUNDS = 40
CREATED = ("created", None)
STEPS = ["group 1", "members 1", "group 2", "members 2"]


@pytest.fixture(autouse=True)
def _fail_when_pg_live_cannot_run():
    if _PG.failure is not None:
        pytest.fail(_PG.failure)


@pytest.fixture
async def world(monkeypatch):
    async with scratch_schema(PG_DSN, Base.metadata, "device_plan_groups") as schema:
        engine = create_async_engine(
            PG_DSN,
            connect_args={"server_settings": {"search_path": schema}},
            pool_size=3,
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


async def _grouped(world, mark: str, *, creates_template: bool = True) -> dict:
    """A plan of two devices, each in a group of its own."""
    names = [f"{mark}-a", f"{mark}-b"]
    world.model.answer = {"devices": [device(name, ip="10.0.0.1") for name in names]}
    plan = await (world.plan_of_both(name=f"T {mark}") if creates_template else world.plan())
    given = [{"name": f"{mark} {n}", "devices": [n]} for n in (1, 2)]
    return await world.grouped(plan, *given)


def _ends(plan: dict) -> list[tuple]:
    return [
        (g["result"], g["reason"], [(m["result"], m["reason"]) for m in g["members"]])
        for g in plan["new_groups"]
    ]


DONE = [("created", None, [CREATED])] * 2


async def _record(world, plan) -> DevicePlan:
    async with world.factory() as db:
        query = select(DevicePlan).where(DevicePlan.id == uuid.UUID(plan["id"]))
        return (await db.execute(query)).scalar_one()


async def test_two_confirms_at_the_same_moment_send_each_request_once(world):
    """And the committed record names the person and the step when each request arrives."""
    arrived = []

    async def note(_body, honest):
        kept = await _record(world, made)
        arrived.append((kept.state, kept.confirmed_by, list(read_steps(kept.steps))[-1]))
        return honest

    world.inventory.on_group = world.inventory.on_members = note
    for number in range(ROUNDS):
        made = await _grouped(world, f"r{number}", creates_template=number % 2 == 0)
        arrived.clear()
        world.inventory.group_writes.clear()
        writes = len(world.inventory.writes)
        answers = await asyncio.gather(*(world.confirm_all(made) for _ in range(2)))
        assert [resp.status_code for resp in answers] == [200, 200]
        assert {resp.json()["state"] for resp in answers} <= {"confirmed", "done"}
        assert arrived == [("confirmed", ADMIN, step) for step in STEPS]
        assert len(world.inventory.group_writes) == 4
        assert len(world.inventory.writes) == writes + 1
        final = (await world.get(made)).json()
        assert (final["state"], _ends(final)) == ("done", DONE)
        for n, letter in ((1, "a"), (2, "b")):
            assert world.inventory.members(f"r{number} {n}") == [f"r{number}-{letter}"]


@pytest.mark.parametrize("step", STEPS)
async def test_a_reader_beside_the_mark_of_a_step_excludes_it_or_waits(world, step):
    """Each step before took all of its time, and a reader comes by just as the confirm marks the
    next. Either it is sent and the reader sees a plan that is being written, or the reader
    closes it and nothing is sent any more."""
    sent_won, ahead, mark = 0, 0.0, store.mark_step
    for number in range(ROUNDS):
        made, early = await _grouped(world, f"m{number}", creates_template=False), []

        async def after(seconds, work):
            await asyncio.sleep(seconds)
            return await work

        async def beside_a_reader(db, plan_id, name, *, seconds):
            if name != step:
                return await mark(db, plan_id, name, seconds=seconds)
            await let_time_pass(world.factory, made, 3600)
            marking = after(max(ahead, 0), mark(db, plan_id, name, seconds=seconds))
            reading = after(max(-ahead, 0), world.get(made, OTHER_ADMIN))
            deadline, read = await asyncio.gather(marking, reading)
            early.append(read.json())
            return deadline

        world.inventory.group_writes.clear()
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(store, "mark_step", beside_a_reader)
            done = (await world.confirm_all(made)).json()
        was_sent = len(world.inventory.group_writes) == 4
        assert was_sent or len(world.inventory.group_writes) == STEPS.index(step)
        [read] = early
        assert read["state"] == ("confirmed" if was_sent else "done")
        assert was_sent or {**read, "mine": True} == done
        assert was_sent is (_ends(done) == DONE)
        assert outcomes(done) == [CREATED] * 2 and done["finished_at"]
        assert (await world.get(made)).json() == done
        sent_won += was_sent
        ahead += 0.001 if was_sent else -0.001
    assert 0 < sent_won < ROUNDS, "both have to win sometimes for this to prove anything"


async def test_readers_during_a_confirm_see_it_written_and_change_nothing(world):
    made, seen = await _grouped(world, "x"), set()

    async def read(_body, honest):
        for plan in await asyncio.gather(*(world.get(made, OTHER_ADMIN) for _ in range(3))):
            ends = {group["result"] for group in plan.json()["new_groups"]}
            seen.add((plan.json()["state"], *ends))
        return honest

    world.inventory.on_group = world.inventory.on_members = world.inventory.on_import = read
    done = (await world.confirm_all(made)).json()
    assert seen == {("confirmed", None)} and _ends(done) == DONE


async def test_no_connection_is_held_in_any_wait_for_the_groups(world):
    held: dict[str, set[int]] = {}

    def note(what, answer=None):
        async def hook(_sent, honest):
            held.setdefault(what, set()).add(world.held())
            return answer or honest

        return hook

    def note_read(what):
        def hook(_request, honest):
            held.setdefault(what, set()).add(world.held())
            return honest

        return hook

    inventory = world.inventory
    inventory.on_template_rehearsal = note("rehearsal")
    inventory.on_groups, inventory.on_list = note_read("names"), note_read("ids")
    inventory.on_group_read = note_read("members")
    made = await _grouped(world, "h")
    # Both answers are lost, so that what settles them is waited for too.
    inventory.on_import = note("import", httpx.ReadTimeout("x"))
    inventory.on_group = note("create", httpx.ReadTimeout("x"))
    inventory.on_members = note("fill", httpx.ReadTimeout("x"))
    inventory.before_template = lambda: note("template")(None, None)
    assert _ends((await world.confirm_all(made)).json()) == DONE
    waits = {"rehearsal", "names", "ids", "members", "import", "create", "fill", "template"}
    assert held == dict.fromkeys(waits, {0})


async def test_a_plan_with_groups_reads_back_exactly_as_it_was_shown(world):
    plan = await world.plan_of_both()
    given = {"name": " Gr\u00fcn \u4e2d\u6587  x ", "devices": [2, 1], "description": " a\n\u200b"}
    made = await world.grouped(plan, given)
    [group] = made["new_groups"]
    assert (group["name"], group["description"]) == ("Gr\u00fcn \u4e2d\u6587  x", " a\n\u200b")
    assert (await world.get(made)).json() == made
    done = (await world.confirm_all(made)).json()
    assert done["fingerprint"] == made["fingerprint"]
    [(_, create), _] = world.inventory.group_writes
    assert create == {"name": group["name"], "description": group["description"]}


async def test_plans_stored_before_a_plan_could_create_groups_stay_as_they_were(world):
    """Plans on a stored template, of a new one alone, and of both, in each state; then back to
    the table before, and forth twice. Going back takes only the open plans with groups, and it
    refuses, with nothing changed, while a confirmed one is stored, done or still written."""
    made: dict[str, dict] = {}
    for kind in ("devices", "template", "both"):
        for state in ("open", "running", "stopped", "lost", "done"):
            mark = f"{kind}-{state}"
            world.model.answer = {"devices": [device(mark, ip="10.0.0.1")]}
            if kind == "devices":
                plan = await world.plan()
            elif kind == "template":
                plan = await world.template_plan(name=mark)
            else:
                plan = await world.plan_of_both(name=mark)
            first = "devices" if kind == "devices" else "template"
            if state in ("running", "stopped"):
                async with world.factory() as db:
                    key = uuid.UUID(plan["id"])
                    assert await store.mark_confirmed(db, key, ADMIN, "ada", first, seconds=150)
                if state == "stopped":
                    await let_time_pass(world.factory, plan, 200)
            elif state in ("lost", "done"):
                lose = (lambda *_: httpx.ReadTimeout("x")) if state == "lost" else None
                world.inventory.on_import = world.inventory.on_template_import = lose
                typed = {"password": TYPED} if plan["rows"] else {}
                assert (await world.confirm_all(plan, passwords=typed)).status_code == 200
                world.inventory.on_import = world.inventory.on_template_import = None
            made[mark] = plan
    still_open = await _grouped(world, "open")
    done, written = await _grouped(world, "done"), await _grouped(world, "written")
    assert (await world.confirm_all(done)).json()["state"] == "done"
    async with world.factory() as db:
        key = uuid.UUID(written["id"])
        assert await store.mark_confirmed(db, key, ADMIN, "ada", "template", seconds=150)

    async def kept() -> dict:
        async with world.factory() as db:
            query = text(
                "SELECT id, to_jsonb(p) - 'new_groups' - 'group_count' AS everything, "
                "rows::text, steps::text, new_template::text FROM device_plans p"
            )
            return {row.id: tuple(row) for row in await db.execute(query)}

    async def answers() -> dict:
        found = {mark: (await world.get(plan)).json() for mark, plan in made.items()}
        listed = await world.client.get("/admin/plans?limit=100", headers=headers())
        mine = {plan["id"] for plan in made.values()}
        found["list"] = [item for item in listed.json()["items"] if item["id"] in mine]
        return found

    said = await answers()
    assert all("new_groups" not in plan and "groups" not in plan for plan in said["list"])
    with_groups = {uuid.UUID(plan["id"]) for plan in (still_open, done, written)}
    everything = await kept()
    before = {key: row for key, row in everything.items() if key not in with_groups}
    migration = _migration("device_plans_create_groups")
    with pytest.raises(RuntimeError, match=r"^2 confirmed plan\(s\) in device_plans"):
        await _run(world, migration.downgrade)
    assert await kept() == everything
    assert _ends((await world.get(done)).json()) == DONE
    async with world.factory() as db:
        ids = [uuid.UUID(plan["id"]) for plan in (done, written)]
        await db.execute(delete(DevicePlan).where(DevicePlan.id.in_(ids)))
        await db.commit()
    for step in (migration.downgrade, migration.upgrade) * 2:
        await _run(world, step)
        assert await kept() == before
    assert await answers() == said
    for mark, plan in made.items():
        if mark.endswith("-open"):
            assert said[mark] == plan
            typed = {"password": TYPED} if plan["rows"] else {}
            assert (await world.confirm_all(plan, passwords=typed)).json()["state"] == "done"


async def test_a_plan_confirmed_while_the_migration_goes_back_is_not_deleted(world):
    made = await _grouped(world, "late")
    await _is_refused_beside_a_confirm(world, made, _migration("device_plans_create_groups"))


async def test_a_plan_a_release_before_this_one_stores_beside_it_creates_no_group(world):
    """While two releases run on one table, the earlier one names neither of the new columns."""
    plan = await world.plan()
    async with world.factory() as db:
        columns = "id, person_id, person_name, template_id, template_name, template_updated_at"
        columns += ", topology_type, fields, rows, explanation, masked_lines, device_count"
        columns += ", refused_count, fingerprint, state, looked_up_to"
        copied = columns.replace("id,", "gen_random_uuid(),", 1)
        statement = f"INSERT INTO device_plans ({columns}) SELECT {copied} FROM device_plans"
        new = (await db.execute(text(f"{statement} RETURNING id"))).scalar_one()
        await db.commit()
    other = {**plan, "id": str(new)}
    read = (await world.get(other)).json()
    assert {**read, "created_at": plan["created_at"]} == other
    assert groups.groups_of(await _record(world, other)) == []
