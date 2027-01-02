"""New device groups for the devices of a plan, through the real app (ADR 0020, issue #2622).

Above all: no confirm changes who sees anything that was there before. A member request holds
only ids of devices its own confirm created, and goes only to a group the same confirm created.
`TestTheIds` goes through each way an id can reach one. Then: what is checked when the groups are
named, the order of the requests and the counts a confirm has to name, each end of a group and of
its members, a confirm that stopped at each point, and that no other route carries a group over.

Inventory is the stand-in of `_plan_world.py`. What needs PostgreSQL is in
`test_device_plan_groups_live_pg.py`, and inventory's own judgment of the same names and bounds in
`tests/unit/test_planned_group_parity.py`.
"""

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx
from app import config as config_module
from app.database import AsyncSessionLocal, Base, engine
from app.main import app
from app.models.device_plan import DevicePlan
from app.services import device_plan_group_steps as group_steps
from app.services import device_plan_groups as groups
from app.services import device_plan_inventory as inventory
from app.services import device_plan_store as store
from app.services.device_plan import PlanContent, fingerprint
from app.services.device_plan_results import HELD_UP_TEXT, NOT_SENT_TEXT
from app.services.device_plan_steps import DEVICES, TEMPLATE, read_steps
from app.services.device_plan_template_ends import (
    TEMPLATE_CHANGED_MEANWHILE_TEXT,
    TEMPLATE_NOT_CHECKED_TEXT,
)
from sqlalchemy import func, select, update

from tests._plan_world import (
    ADMIN,
    CHANGED_SINCE,
    OTHER_ADMIN,
    TEMPLATE_ID,
    TYPED,
    device,
    headers,
    let_time_pass,
    make_world,
    outcomes,
    token,
)
from tests._tables import form, mapped

CREATED = ("created", None)
LOST_GROUP = ("not_known", groups.LOST_GROUP_TEXT)
LOST_MEMBER = ("not_known", groups.LOST_MEMBER_TEXT)
TAKEN = ("refused", "Device group 'Leaves' already exists.")
STOPPED_GROUP = ("not_tried", groups.GROUP_NOT_REACHED_TEXT)
PAST_EVERY_STEP = 3600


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


def _refusal(resp) -> tuple[int, str]:
    detail = resp.json()["detail"]
    assert set(detail) == {"code", "message"} and detail["message"]
    return resp.status_code, detail["code"]


async def _count() -> int:
    async with AsyncSessionLocal() as db:
        return (await db.execute(select(func.count()).select_from(DevicePlan))).scalar()


async def _stored(plan) -> DevicePlan:
    async with AsyncSessionLocal() as db:
        query = select(DevicePlan).where(DevicePlan.id == uuid.UUID(plan["id"]))
        return (await db.execute(query)).scalar_one()


def _model_lists(world, count: int) -> list[str]:
    names = [f"leaf-{n:02}" for n in range(1, count + 1)]
    world.model.answer = {
        "devices": [device(name, ip=f"10.0.0.{n}") for n, name in enumerate(names, 1)],
        "explanation": "x",
    }
    return names


async def _plan(world, *, creates_template: bool = False, devices: int = 2) -> dict:
    _model_lists(world, devices)
    return await (world.plan_of_both() if creates_template else world.plan())


def _named(name: str, devices="all", **parts) -> dict:
    return {"name": name, "devices": devices, **parts}


def _ends(plan: dict) -> list:
    """Each group's word, and the word of each of its members. What is left to do by hand is taken
    off its reason, after judging that exactly a group with a device left out says it, and one that
    was refused in its own words."""
    rows, ends = dict(enumerate(outcomes(plan), start=1)), []
    for group in plan["new_groups"]:
        members, reason = [(m["result"], m["reason"]) for m in group["members"]], group["reason"]
        may_be_left = any(
            rows[member["row"]][0] in ("created", "not_known") and member["result"] != "created"
            for member in group["members"]
        )
        is_refused = group["result"] == "refused"
        text = groups.GROUP_BY_HAND_TEXT if is_refused else groups.FINISH_BY_HAND_TEXT
        told, by_hand, rest = (reason or "").partition(text)
        assert bool(by_hand) is may_be_left and not rest
        ends.append(((group["result"], told.strip() or None if by_hand else reason), members))
    return ends


def _member_requests(world) -> list[tuple[str, list[str]]]:
    """The group and the devices of each member request, as ids."""
    return [
        (path.split("/")[2], body["device_ids"])
        for path, body in world.inventory.group_writes
        if path.endswith("/bulk")
    ]


def _sent(world) -> list[str]:
    """Each request that can write, in order."""
    names = {
        "/templates/import": "template",
        "/devices/import": "devices",
        "/device-groups": "group",
    }
    return [
        names.get(r.url.path, "members")
        for r in world.inventory.requests
        if r.method == "POST"
        and r.url.path != "/import/rehearsal"
        and r.url.params.get("dry_run") != "true"
    ]


# --- What is planned ------------------------------------------------------------------------


@pytest.mark.parametrize("creates_template", [False, True])
async def test_groups_make_a_new_plan_of_the_same_devices_and_create_nothing(
    world, creates_template
):
    world.inventory.store("leaf-02", OTHER_ADMIN)
    plan = await _plan(world, creates_template=creates_template, devices=4)
    calls = len(world.model.calls)
    made = await world.grouped(
        plan, _named("  Leaves ", [3, 1], description="Two of them"), _named("Spare", [4])
    )
    assert made["from_plan_id"] == plan["id"] and made["id"] != plan["id"]
    assert made["groups"] == 2 and made["fingerprint"] != plan["fingerprint"]
    unchanged = set(plan) - {"id", "from_plan_id", "fingerprint", "created_at"}
    assert {k: made[k] for k in unchanged} == {k: plan[k] for k in unchanged}
    assert [(g["name"], g["description"], g["group_id"]) for g in made["new_groups"]] == [
        ("Leaves", "Two of them", None),
        ("Spare", None, None),
    ]
    empty = {"result": None, "reason": None}
    assert [g["members"] for g in made["new_groups"]] == [
        [{"row": 1, **empty}, {"row": 3, **empty}],
        [{"row": 4, **empty}],
    ]
    assert all("only administrators see its devices" in g["who_sees"] for g in made["new_groups"])
    assert all("No Pool" in g["who_sees"] for g in made["new_groups"])
    assert _sent(world) == [] and len(world.model.calls) == calls
    assert (await world.get(plan)).json() == plan
    assert (await world.get(made)).json() == made
    listed = (await world.client.get("/admin/plans", headers=headers())).json()["items"]
    of = {item["id"]: item.get("groups") for item in listed}
    assert (of[plan["id"]], of[made["id"]]) == (None, 2)


async def test_all_means_each_device_a_confirm_creates(world):
    world.inventory.store("leaf-02", OTHER_ADMIN)
    made = await world.grouped(await _plan(world, devices=3))
    assert [m["row"] for m in made["new_groups"][0]["members"]] == [1, 3]


@pytest.mark.parametrize(
    ("given", "refusal"),
    [
        ([_named("A", [1]), _named("A ", [2])], (422, "group_named_twice")),
        ([_named("A", [])], (422, "group_without_devices")),
        ([_named("A", [2])], (422, "group_row_not_created")),
        ([_named("A", [1, 4])], (422, "group_row_not_created")),
        ([_named("A", [1, 1])], (422, "device_in_two_groups")),
        ([_named("A"), _named("B", [3])], (422, "device_in_two_groups")),
        ([_named("Stored", [1])], (409, "group_name_taken")),
        ([_named("\tStored\u00a0", [1])], (409, "group_name_taken")),
    ],
)
async def test_groups_that_cannot_be_made_make_no_plan(world, given, refusal):
    world.inventory.store("leaf-02", OTHER_ADMIN)
    world.inventory.store_group("Stored", OTHER_ADMIN)
    plan = await _plan(world, devices=3)
    asked = len(world.inventory.requests)
    assert _refusal(await world.group(plan, *given)) == refusal
    assert await _count() == 1
    # What the plan alone can say is said before inventory is asked anything.
    assert (len(world.inventory.requests) == asked) is (refusal[0] == 422)


@pytest.mark.parametrize("blank", ["", " \t"])
async def test_a_blank_description_is_none(world, blank):
    made = await world.grouped(await _plan(world), _named("x", description=blank))
    assert made["new_groups"][0]["description"] is None


@pytest.mark.parametrize("name", ["stored", "Stored  Two", "Store\u0301d", "Stored."])
async def test_a_name_that_is_not_letter_by_letter_a_stored_one_is_free(world, name):
    """Inventory compares names so (`tests/unit/test_planned_group_parity.py`)."""
    for stored in ("Stored", "Stored Two", "Stor\u00e9d"):
        world.inventory.store_group(stored, OTHER_ADMIN)
    made = await world.grouped(await _plan(world), _named(name))
    assert made["new_groups"][0]["name"] == name


@pytest.mark.parametrize(
    "group",
    [
        _named(""),
        _named(" \u00a0\t"),
        _named("x" * 101),
        _named("a\x00b"),
        _named("x", description="d" * 2001),
        _named("x", description="a\x00"),
        _named("x", [0]),
        _named("x", [501]),
        _named("x", ["1"]),
        _named("x", [True]),
        _named("x", [1.5]),
        _named("x", "leaf-01"),
        _named("x", [str(uuid.uuid4())]),
        {"name": "x"},
        {"name": "x", "devices": "all", "id": str(uuid.uuid4())},
        {"name": "x", "devices": "all", "group_id": str(uuid.uuid4())},
        {"name": "x", "devices": "all", "device_ids": [str(uuid.uuid4())]},
        {"name": "x", "devices": "all", "user_group_ids": [str(uuid.uuid4())]},
    ],
)
async def test_a_request_of_another_shape_is_refused_and_has_no_place_for_an_id(world, group):
    plan = await _plan(world)
    asked = len(world.inventory.requests)
    assert (await world.group(plan, group)).status_code == 422
    assert len(world.inventory.requests) == asked and await _count() == 1


async def test_half_a_character_is_refused(world):
    """A text no service could store or send on."""
    plan = await _plan(world)
    for group in (_named("a\ud800"), _named("x", description="\ud800")):
        sent = {**headers(), "content-type": "application/json"}
        path, body = f"/admin/plans/{plan['id']}/groups", json.dumps({"groups": [group]})
        assert (await world.client.post(path, content=body, headers=sent)).status_code == 422


async def test_the_bounds_of_a_request_are_taken(world):
    plan = await _plan(world, devices=6)
    longest = _named(f" {'x' * 100} ", [1], description="d" * 2000)
    five = [longest, *(_named(f"g{n}", [n]) for n in range(2, 6))]
    assert len((await world.grouped(plan, *five))["new_groups"]) == 5
    assert (await world.group(plan, *five, _named("g6", [6]))).status_code == 422
    body = {"groups": []}
    path = f"/admin/plans/{plan['id']}/groups"
    assert (await world.client.post(path, json=body, headers=headers())).status_code == 422


async def test_a_name_on_a_later_page_of_the_list_is_found(world):
    for number in range(500):
        world.inventory.store_group(f"a{number:03}", OTHER_ADMIN)
    world.inventory.store_group("z", OTHER_ADMIN)
    plan = await _plan(world)
    assert _refusal(await world.group(plan, _named("z"))) == (409, "group_name_taken")


@pytest.mark.parametrize(
    ("answer", "refusal"),
    [
        (httpx.Response(401, json={"detail": "x"}), (401, "inventory_refused")),
        (httpx.Response(403, json={"detail": "x"}), (403, "inventory_refused")),
        (httpx.Response(500), (503, "inventory_unreachable")),
        (httpx.ReadTimeout("x"), (503, "inventory_unreachable")),
        (httpx.ConnectError("x"), (503, "inventory_unreachable")),
        (httpx.Response(200, json={}), (503, "inventory_unreachable")),
        (httpx.Response(200, json={"items": [{"name": "x"}]}), (503, "inventory_unreachable")),
    ],
)
async def test_names_that_cannot_be_read_make_no_plan(world, answer, refusal):
    plan = await _plan(world)
    world.inventory.on_groups = lambda *_: answer
    assert _refusal(await world.group(plan)) == refusal
    assert await _count() == 1


async def test_only_an_open_plan_of_the_persons_with_a_device_gets_groups(world):
    async def refused(plan, person=ADMIN):
        return _refusal(await world.group(plan, sent_headers=headers(person=person)))

    assert await refused({"id": str(uuid.uuid4())}) == (404, "plan_not_found")
    assert await refused(await world.template_plan()) == (409, "plan_has_no_devices")
    plan = await _plan(world)
    assert await refused(plan, OTHER_ADMIN) == (404, "plan_not_found")
    await world.confirm_all(plan)
    assert await refused(plan) == (409, "plan_not_open")
    all_taken = await _plan(world)
    assert all_taken["refused"] == 2
    assert await refused(all_taken) == (409, "plan_has_no_devices")


async def test_the_devices_are_rehearsed_again_and_the_template_has_to_be_the_reviewed_one(world):
    plan = await _plan(world, devices=3)
    world.inventory.store("leaf-02", OTHER_ADMIN)
    assert _refusal(await world.group(plan, _named("x", [1, 2]))) == (422, "group_row_not_created")
    made = await world.grouped(plan)
    assert [m["row"] for m in made["new_groups"][0]["members"]] == [1, 3]
    assert made["refused"] == 1 and made["rows"][1]["refused"]
    world.inventory.template = {**world.inventory.template, "updated_at": "later"}
    assert _refusal(await world.group(plan)) == (409, "template_changed")
    both = await _plan(world, creates_template=True)
    world.inventory.store_template({"name": both["template_name"]}, OTHER_ADMIN)
    assert _refusal(await world.group(both)) == (422, "template_refused")


async def test_groups_need_no_provider_and_no_quota(world, monkeypatch):
    plan = await _plan(world)
    monkeypatch.setattr(config_module.settings, "ai_api_key", "")
    monkeypatch.setattr(config_module.settings, "ai_daily_token_quota", 1)
    assert (await world.group(plan)).status_code == 201


async def test_the_groups_of_a_plan_are_replaced_whole(world):
    first = await world.grouped(await _plan(world), _named("One", [1]), _named("Two", [2]))
    second = await world.grouped(first, _named("Three", [2]))
    assert [g["name"] for g in second["new_groups"]] == ["Three"] and second["groups"] == 1
    assert (await world.get(first)).json() == first


# --- The fingerprint, and the counts a confirm names -------------------------------------------


def test_the_fingerprint_covers_the_groups_and_leaves_them_out_of_a_plan_without_any():
    parts = dict(
        template_id=TEMPLATE_ID,
        template_name="Leaf Switch",
        template_updated_at="2026-12-01T10:00:00Z",
        topology_type="PHYSICAL",
        fields=[],
        rows=[],
        masked_lines=[],
        from_plan_id=None,
    )
    group = {"name": "Leaves", "description": None, "rows": [1, 2]}
    of = {
        json.dumps(change): fingerprint(PlanContent(**parts, new_groups=change))
        for change in (
            None,
            [group],
            [{**group, "name": "leaves"}],
            [{**group, "description": ""}],
            [{**group, "rows": [1]}],
            [group, {**group, "name": "x", "rows": [3]}],
        )
    }
    assert len(set(of.values())) == 6
    assert of["null"] == fingerprint(PlanContent(**parts))
    # Both were computed by hand from the JSON text, and the first is main's.
    assert of["null"] == "997bffb71d4b37a9f660be1b4f90d7303736b12758739b0e4d6d4a22a925d575"
    assert (
        of[json.dumps([group])]
        == "ed019359b2a32b2fd61aff492d907db2ad5d477a68e0aaebe308a8b1c637126f"
    )


@pytest.mark.parametrize("creates_template", [False, True])
async def test_a_confirm_that_does_not_name_every_count_writes_nothing(world, creates_template):
    made = await world.grouped(await _plan(world, creates_template=creates_template))
    right = {"template": int(creates_template), "devices": 2, "groups": 1}
    wrong = [None, *({**right, key: right[key] + by} for key in right for by in (1, -1))]
    for writes in wrong:
        if writes and min(writes.values()) < 0:
            continue
        refused = await world.confirm(made, writes=writes)
        assert _refusal(refused) == (409, "not_all_shown")
    what = "1 new template, 2 devices, and 1 device group"
    assert (what if creates_template else "2 devices and 1 device group") in refused.text
    assert _sent(world) == [] and (await world.get(made)).json()["state"] == "open"
    done = (await world.confirm(made, writes=right)).json()
    assert done["state"] == "done" and _ends(done) == [(CREATED, [CREATED, CREATED])]


async def test_groups_altered_in_the_store_are_another_plan(world):
    made = await world.grouped(await _plan(world))
    kept = await _stored(made)
    async with AsyncSessionLocal() as db:
        changed = [{**kept.new_groups[0], "name": "No Pool"}]
        where = DevicePlan.id == uuid.UUID(made["id"])
        await db.execute(update(DevicePlan).where(where).values(new_groups=changed))
        await db.commit()
    assert _refusal(await world.confirm_all(made)) == (409, "another_plan")
    assert _sent(world) == []


# --- The confirm --------------------------------------------------------------------------------


@pytest.mark.parametrize("creates_template", [False, True])
async def test_the_parts_are_written_in_order_each_once_and_exactly_as_shown(
    world, creates_template
):
    """The record names each step when its request arrives, and both directions of the first
    invariant: each group gets its own devices, each once, and nothing else."""
    world.inventory.store("old-01", OTHER_ADMIN)
    old = world.inventory.store_group("Old", OTHER_ADMIN)
    old["devices"].append(world.inventory.devices["old-01"]["id"])
    plan = await _plan(world, creates_template=creates_template, devices=4)
    made = await world.grouped(
        plan, _named("Leaves", [1, 3], description="d"), _named("Spare", [4])
    )
    on_record = []

    async def note(_body, honest):
        kept = await _stored(made)
        on_record.append((kept.state, str(kept.confirmed_by), list(read_steps(kept.steps))[-1]))
        return honest

    world.inventory.on_group = world.inventory.on_members = note
    done = (await world.confirm_all(made)).json()
    first = ["template"] if creates_template else []
    assert _sent(world) == [*first, "devices", "group", "members", "group", "members"]
    steps = ["group 1", "members 1", "group 2", "members 2"]
    assert on_record == [("confirmed", str(ADMIN), step) for step in steps]
    creates = [body for path, body in world.inventory.group_writes if path == "/device-groups"]
    assert creates == [
        {"name": "Leaves", "description": "d"},
        {"name": "Spare", "description": None},
    ]
    assert world.inventory.members("Leaves") == ["leaf-01", "leaf-03"]
    assert world.inventory.members("Spare") == ["leaf-04"]
    assert world.inventory.members("Old") == ["old-01"]
    assert _ends(done) == [(CREATED, [CREATED, CREATED]), (CREATED, [CREATED])]
    ids = [g["group_id"] for g in done["new_groups"]]
    assert ids == [world.inventory.groups[name]["id"] for name in ("Leaves", "Spare")]
    assert done["state"] == "done" and done["finished_at"] and done["problem"] is None
    record = read_steps((await _stored(made)).steps)
    assert list(record) == [*([TEMPLATE] if creates_template else []), DEVICES, *steps]
    writes = len(_sent(world))
    for again in (await world.confirm_all(made), await world.get(made)):
        assert again.json() == done
    assert len(_sent(world)) == writes


async def test_every_request_for_a_group_carries_the_callers_token_and_no_other(world):
    made = await world.grouped(await _plan(world))
    world.inventory.on_group = lambda *_: httpx.ReadTimeout("x")
    sent = headers()
    await world.confirm_all(made, sent)
    asked = [r for r in world.inventory.requests if r.url.path.startswith("/device-groups")]
    assert len(asked) >= 3
    assert all("x-internal-token" not in r.headers for r in asked)
    assert all(r.headers["authorization"] == sent["Authorization"] for r in asked[1:])


async def test_no_typed_password_is_in_a_request_for_a_group_or_in_the_record(world):
    made = await world.grouped(await _plan(world, creates_template=True))
    await world.confirm_all(made)
    assert TYPED not in json.dumps(world.inventory.group_writes)
    kept = await _stored(made)
    assert TYPED not in json.dumps([kept.steps, kept.results, kept.new_groups])


# --- The first invariant: every way an id can reach a member request -------------------------


class TestTheIds:
    """A group's id comes from `_created` alone, which has two callers: the answer of the create,
    and the group of the name after a lost answer. A device's id comes from `created_ids` alone:
    the devices on the plan's template since the step. Nothing else writes `ids` of a step."""

    @pytest.mark.parametrize(
        ("answer", "ends"),
        [
            # The create's answer, in every shape that does not name the group just created.
            ("another person's group", "settled"),
            ("a group without a creator", "settled"),
            ("another name", "settled"),
            ("no id", "settled"),
            ("no body", "settled"),
            ("a list", "settled"),
            ("a stored group in a 409", "refused"),
            ("a stored group in a 500", "settled"),
        ],
    )
    async def test_an_answer_that_names_a_group_this_confirm_did_not_create(
        self, world, answer, ends
    ):
        old = world.inventory.store_group("Old", OTHER_ADMIN)
        made = await world.grouped(await _plan(world))

        def answered(_body, honest):
            body = honest.json()
            foreign = world.inventory._group_answer(old)
            return {
                "another person's group": httpx.Response(201, json={**foreign, "name": "Leaves"}),
                "a group without a creator": httpx.Response(201, json={**body, "created_by": None}),
                "another name": httpx.Response(201, json={**foreign, "created_by": str(ADMIN)}),
                "no id": httpx.Response(201, json={**body, "id": None}),
                "no body": httpx.Response(201),
                "a list": httpx.Response(201, json=[body]),
                "a stored group in a 409": httpx.Response(409, json={**foreign, "detail": "no"}),
                "a stored group in a 500": httpx.Response(500, json=foreign),
            }[answer]

        world.inventory.on_group = answered
        done = (await world.confirm_all(made)).json()
        assert world.inventory.groups["Old"]["devices"] == []
        if ends == "settled":
            [(group_id, _)] = _member_requests(world)
            assert group_id == world.inventory.groups["Leaves"]["id"]
            assert _ends(done) == [(CREATED, [CREATED, CREATED])]
        else:
            assert _member_requests(world) == []
            assert done["new_groups"][0]["group_id"] is None

    @pytest.mark.parametrize("lost", [False, True])
    @pytest.mark.parametrize(
        ("person", "seconds"), [(OTHER_ADMIN, -60), (OTHER_ADMIN, 5), (None, 5), (ADMIN, -60)]
    )
    async def test_a_name_taken_between_the_review_and_the_create_gets_no_member(
        self, world, lost, person, seconds
    ):
        made = await world.grouped(await _plan(world))

        def take(*_):
            at = datetime.now(UTC) + timedelta(seconds=seconds)
            world.inventory.store_group("Leaves", person, at)

        def answered(_body, honest):
            del world.inventory.groups["Leaves"]
            take()
            return httpx.ReadTimeout("x")

        if lost:
            world.inventory.on_group = answered
        else:
            take()
        done = (await world.confirm_all(made)).json()
        assert _member_requests(world) == [] and world.inventory.members("Leaves") == []
        assert _ends(done) == [(TAKEN, [("not_tried", groups.NO_GROUP_TEXT)] * 2)]
        assert done["new_groups"][0]["group_id"] is None
        assert (await world.get(made)).json() == done

    @pytest.mark.parametrize(
        "change",
        [
            {"user_groups": [str(uuid.uuid4())]},
            {"devices": [str(uuid.uuid4())]},
            {"modified_by": str(OTHER_ADMIN)},
            {"description": "another"},
        ],
    )
    async def test_a_group_found_after_a_lost_answer_is_filled_only_as_it_was_created(
        self, world, change
    ):
        """One the person made by hand since the mark cannot be told from the plan's, and can
        have a user group by now: nobody but administrators may see what is put in it."""
        made = await world.grouped(await _plan(world))

        def answered(*_):
            world.inventory.groups["Leaves"] |= change
            return httpx.ReadTimeout("x")

        world.inventory.on_group = answered
        done = (await world.confirm_all(made)).json()
        assert _member_requests(world) == []
        not_filled = ("not_tried", groups.GROUP_NOT_AS_CREATED_TEXT)
        assert _ends(done) == [(("created", groups.GROUP_CHANGED_TEXT), [not_filled] * 2)]

    @pytest.mark.parametrize("remade_by", [None, ADMIN, OTHER_ADMIN])
    async def test_a_group_renamed_or_deleted_after_its_create_is_not_looked_for_by_name(
        self, world, remade_by
    ):
        made = await world.grouped(await _plan(world))

        def answered(_body, honest):
            mine = world.inventory.groups.pop("Leaves")
            if remade_by is None:
                world.inventory.groups["Renamed"] = mine | {"name": "Renamed"}
            else:
                world.inventory.store_group("Leaves", remade_by)
            return honest

        world.inventory.on_group = answered
        done = (await world.confirm_all(made)).json()
        if remade_by is None:
            assert world.inventory.members("Renamed") == ["leaf-01", "leaf-02"]
            assert _ends(done) == [(CREATED, [CREATED, CREATED])]
        else:
            assert world.inventory.members("Leaves") == []
            gone = ("refused", "Device group not found")
            assert _ends(done) == [(CREATED, [gone, gone])]

    @pytest.mark.parametrize("creates_template", [False, True])
    @pytest.mark.parametrize(
        ("case", "is_member"),
        [
            ("refused, another person's", False),
            ("refused, the person's own from before", False),
            ("refused, the person's own, made by hand since the mark", False),
            ("lost, another person's", False),
            ("lost, the person's own from before", False),
            ("changed, the person's own, made by hand since the mark", False),
            ("lost, created", True),
            # Another device than the import's, which HERD cannot tell from it (section 10).
            ("lost, the person's own, made by hand since the mark", True),
            ("created, then replaced by the same person", True),
            ("created, then replaced by another person", False),
            ("created, then replaced on another template", False),
            ("created, then deleted, and an older one of the person's given its name", False),
            ("created, then deleted", False),
            ("created, then renamed", False),
            ("created, and listed without an id", False),
        ],
    )
    async def test_a_device_this_confirm_did_not_create_is_in_no_request(
        self, world, creates_template, case, is_member
    ):
        made = await world.grouped(await _plan(world, creates_template=creates_template))
        taken = world.inventory.devices
        before = datetime.now(UTC) - timedelta(days=1)

        def on(template_id=None):
            stored = world.inventory.templates.get(made["template_name"], {"id": TEMPLATE_ID})
            return template_id or stored["id"]

        def imported(_sent, honest):
            what, _, whose = case.partition(", ")
            if "own" in whose or whose.startswith("another person's"):
                person = ADMIN if "own" in whose else OTHER_ADMIN
                at = None if "by hand" in whose else before
                world.inventory.store("leaf-02", person, at, on())
                rows = honest.json()["rows"]
                action = "update" if what == "changed" else "reject"
                rows[1] |= {"action": action, "reason": "Device with name 'leaf-02' exists"}
                honest = httpx.Response(200, json={"dry_run": False, "rows": rows})
            if whose == "then replaced by another person":
                world.inventory.store("leaf-02", OTHER_ADMIN, template_id=on())
            if whose == "then replaced by the same person":
                world.inventory.store("leaf-02", ADMIN, template_id=on())
            if whose == "then replaced on another template":
                world.inventory.store("leaf-02", ADMIN, template_id=str(uuid.uuid4()))
            if whose.startswith("then deleted, and an older one"):
                world.inventory.store("leaf-02", ADMIN, before, on())
            if whose == "then deleted":
                del taken["leaf-02"]
            if whose == "then renamed":
                taken["x"] = taken.pop("leaf-02") | {"name": "x"}
            if whose == "and listed without an id":
                taken["leaf-02"]["id"] = None
            return httpx.ReadTimeout("x") if what == "lost" else honest

        world.inventory.on_import = imported
        done = (await world.confirm_all(made)).json()
        mine = {name: taken[name]["id"] for name in ("leaf-01", "leaf-02") if name in taken}
        wanted = [mine["leaf-01"], *([mine["leaf-02"]] if is_member else [])]
        assert [ids for _, ids in _member_requests(world)] == [wanted]
        [(group, [first, second])] = _ends(done)
        assert (group, first) == (CREATED, CREATED)
        assert second[0] == ("created" if is_member else "not_tried")
        assert (await world.get(made)).json() == done

    @pytest.mark.parametrize("first", ["missing", "unread"])
    @pytest.mark.parametrize("second", ["missing", "unread"])
    @pytest.mark.parametrize("grouped", [[[1, 2, 3]], [[1, 2], [3]], [[1], [2], [3]]])
    async def test_a_device_left_out_says_whether_it_was_not_found_or_not_known(
        self, world, first, second, grouped
    ):
        """One that was created and is gone, and one whose answer was lost and whose name could not
        be read before the ids were. A later opening learns of the second and not another reason."""
        plan = await _plan(world, devices=3)
        made = await world.grouped(plan, *(_named(f"G{rows}", rows) for rows in grouped))
        ends, reads = (first, second, "created"), []

        def answered(_sent, honest):
            rows = honest.json()["rows"]
            for row, end in zip(rows, ends, strict=True):
                if end == "missing":
                    del world.inventory.devices[row["identity"]]
                if end == "unread":
                    row |= {"action": "reject", "reason": "the row could not be imported"}
            return httpx.Response(200, json={"dry_run": False, "rows": rows})

        def not_read_at_first(_request, honest):
            reads.append(1)
            is_look_up = len(reads) == 1 and "unread" in ends
            return httpx.Response(503) if is_look_up else honest

        world.inventory.on_import, world.inventory.on_list = answered, not_read_at_first
        world.inventory.on_search = lambda *_: httpx.Response(503)
        done = (await world.confirm_all(made)).json()
        known = {"missing": "created", "unread": "not_known", "created": "created"}
        assert [outcome for outcome, _ in outcomes(done)] == [known[end] for end in ends]
        third = world.inventory.devices["leaf-03"]["id"]
        assert [ids for _, ids in _member_requests(world)] == [[third]]
        alone = {"missing": groups.DEVICE_NOT_FOUND_TEXT, "unread": groups.DEVICE_NOT_KNOWN_TEXT}
        wanted = []
        for its in ([ends[row - 1] for row in rows] for rows in grouped):
            if "created" in its:
                members = [("not_tried", alone[end]) if end in alone else CREATED for end in its]
                wanted.append((CREATED, members))
                continue
            is_missing = "missing" in its
            why = groups.NO_DEVICE_FOUND_TEXT if is_missing else groups.NO_DEVICE_KNOWN_TEXT
            no_group = ("not_tried", groups.NO_GROUP_TEXT)
            wanted.append((("not_tried", why), [no_group] * len(its)))
        assert _ends(done) == wanted
        # The list the ids came from held the second kind, so no sentence may blame the inventory.
        assert "inventory" not in groups.DEVICE_NOT_KNOWN_TEXT + groups.NO_DEVICE_KNOWN_TEXT
        world.inventory.on_search = None
        later = (await world.get(made)).json()
        assert outcomes(later) == [CREATED] * 3 and _ends(later) == _ends(done)

    async def test_a_record_without_what_was_known_of_a_device_left_out_reads(self, world):
        """A plan confirmed before that was kept: it opens, and says what it said then."""
        made = await world.grouped(await _plan(world))

        def one_is_gone(_sent, honest):
            del world.inventory.devices["leaf-02"]
            return honest

        world.inventory.on_import = one_is_gone
        done = (await world.confirm_all(made)).json()
        async with AsyncSessionLocal() as db:
            stored = await db.get(DevicePlan, uuid.UUID(made["id"]))
            stored.steps = stored.steps | {"devices": stored.steps["devices"] | {"rows": {}}}
            await db.commit()
        later = await world.get(made)
        assert later.status_code == 200 and later.json() == done

    async def test_no_other_group_and_no_stored_device_is_touched_by_any_end(self, world):
        """Each request of the groups lost, refused, or answered, with stored ones beside them."""
        world.inventory.store("old-01", OTHER_ADMIN)
        old_device = world.inventory.devices["old-01"]["id"]
        world.inventory.store_group("Old", ADMIN, datetime.now(UTC) - timedelta(days=1))
        answers = (None, httpx.ReadTimeout("x"), httpx.Response(500), httpx.Response(403))
        for number, (on_group, on_members) in enumerate((a, b) for a in answers for b in answers):
            world.inventory.group_writes.clear()
            world.model.answer = {
                "devices": [device(f"d{number}-{n}", ip="10.0.0.1") for n in (1, 2)],
                "explanation": "",
            }
            made = await world.grouped(await world.plan(), _named(f"G{number}"))
            before = set(world.inventory.groups)
            world.inventory.on_group = on_group and (lambda *_, a=on_group: a)
            world.inventory.on_members = on_members and (lambda *_, a=on_members: a)
            await world.confirm_all(made)
            await world.get(made)
            for group_id, ids in _member_requests(world):
                [name] = [n for n, g in world.inventory.groups.items() if g["id"] == group_id]
                assert name not in before and name == f"G{number}"
                mine = [world.inventory.devices[f"d{number}-{n}"]["id"] for n in (1, 2)]
                assert ids == mine and old_device not in ids
            assert world.inventory.groups["Old"]["devices"] == []


# --- Each end ------------------------------------------------------------------------------------


class TestTheEnds:
    @pytest.mark.parametrize(
        ("is_stored", "end", "group", "members"),
        [
            (True, None, CREATED, [CREATED, CREATED]),
            (True, httpx.ReadTimeout("x"), CREATED, [CREATED, CREATED]),
            (True, httpx.Response(500), CREATED, [CREATED, CREATED]),
            (False, httpx.ReadTimeout("x"), LOST_GROUP, groups.GROUP_NOT_KNOWN_TEXT),
            (False, httpx.RemoteProtocolError("x"), LOST_GROUP, groups.GROUP_NOT_KNOWN_TEXT),
            (False, httpx.Response(500), LOST_GROUP, groups.GROUP_NOT_KNOWN_TEXT),
            (False, httpx.Response(503), LOST_GROUP, groups.GROUP_NOT_KNOWN_TEXT),
            (False, httpx.Response(302), LOST_GROUP, groups.GROUP_NOT_KNOWN_TEXT),
            (
                False,
                httpx.Response(403, json={"detail": "Admins only"}),
                ("refused", "Admins only."),
                groups.NO_GROUP_TEXT,
            ),
            (
                False,
                httpx.Response(422, json={"detail": [{"loc": ["body", "name"], "msg": "no"}]}),
                ("refused", "name: no."),
                groups.NO_GROUP_TEXT,
            ),
            (
                False,
                httpx.Response(401),
                ("refused", "The inventory gave no reason HERD can show (HTTP 401)."),
                groups.NO_GROUP_TEXT,
            ),
            (False, httpx.ConnectError("x"), ("not_tried", NOT_SENT_TEXT), groups.NO_GROUP_TEXT),
        ],
    )
    async def test_each_end_of_a_group(self, world, is_stored, end, group, members):
        """The second group goes on, whatever became of the first."""
        plan = await _plan(world, devices=3)
        made = await world.grouped(plan, _named("Leaves", [1, 3]), _named("Spare", [2]))

        def answered(body, honest):
            if body["name"] != "Leaves":
                return honest
            if not is_stored:
                del world.inventory.groups["Leaves"]
            return end or honest

        world.inventory.on_group = answered
        done = (await world.confirm_all(made)).json()
        members = members if isinstance(members, list) else [("not_tried", members)] * 2
        assert _ends(done) == [(group, members), (CREATED, [CREATED])]
        assert outcomes(done) == [CREATED] * 3
        assert (done["new_groups"][0]["group_id"] is None) is (group[0] != "created")
        writes = len(_sent(world))
        assert (await world.get(made)).json() == done and len(_sent(world)) == writes

    @pytest.mark.parametrize(
        ("is_stored", "end", "member"),
        [
            (True, httpx.ReadTimeout("x"), CREATED),
            (True, httpx.Response(500), CREATED),
            (True, httpx.Response(200), CREATED),
            (True, httpx.Response(200, json={"added": "2", "skipped": 0}), CREATED),
            (True, httpx.Response(200, json={"added": True, "skipped": 0}), CREATED),
            (False, httpx.ReadTimeout("x"), LOST_MEMBER),
            (False, httpx.Response(500), LOST_MEMBER),
            (False, httpx.Response(200, json={"added": 0, "skipped": 2}), LOST_MEMBER),
            (False, httpx.Response(200, json={"added": 1, "skipped": 1}), LOST_MEMBER),
            (False, httpx.Response(200, json={"added": 1, "skipped": 0}), LOST_MEMBER),
            (False, httpx.Response(200, json={"added": 2, "skipped": 1}), LOST_MEMBER),
            (False, httpx.Response(200, json=[]), LOST_MEMBER),
            (False, httpx.Response(404, json={"detail": "gone"}), ("refused", "gone")),
            (False, httpx.ConnectError("x"), ("not_tried", NOT_SENT_TEXT)),
        ],
    )
    async def test_each_end_of_the_members(self, world, is_stored, end, member):
        made = await world.grouped(await _plan(world))

        def answered(_body, _honest):
            if not is_stored:
                world.inventory.groups["Leaves"]["devices"] = []
            return end

        world.inventory.on_members = answered
        done = (await world.confirm_all(made)).json()
        assert _ends(done) == [(CREATED, [member, member])]
        assert (await world.get(made)).json() == done and _sent(world).count("members") == 1

    @pytest.mark.parametrize(
        ("hook", "end", "reason"),
        [
            (None, None, None),
            ("on_group", "lost", f"{groups.LOST_GROUP_TEXT} {groups.FINISH_BY_HAND_TEXT}"),
            ("on_group", "not sent", f"{NOT_SENT_TEXT} {groups.FINISH_BY_HAND_TEXT}"),
            ("on_group", "refused", f"no. {groups.GROUP_BY_HAND_TEXT}"),
            ("on_members", "lost", groups.FINISH_BY_HAND_TEXT),
            ("on_members", "not sent", groups.FINISH_BY_HAND_TEXT),
            ("on_members", "refused", groups.FINISH_BY_HAND_TEXT),
            ("on_list", "lost", f"{groups.DEVICES_NOT_READ_TEXT} {groups.FINISH_BY_HAND_TEXT}"),
            ("on_import", "refused", groups.NO_DEVICE_CREATED_TEXT),
            ("on_import", "not sent", groups.NO_DEVICE_CREATED_TEXT),
        ],
    )
    async def test_a_group_with_a_device_left_out_says_what_to_do_by_hand(
        self, world, hook, end, reason
    ):
        """Stopped or refused. No other group says it: one that is whole, or one without a
        device."""
        made = await world.grouped(await _plan(world))

        def answered(*_):
            world.inventory.groups.clear()
            return {
                "lost": httpx.ReadTimeout("x"),
                "not sent": httpx.ConnectError("x"),
                "refused": httpx.Response(403, json={"detail": "no"}),
            }[end]

        if hook is not None:
            setattr(world.inventory, hook, answered)
        done = (await world.confirm_all(made)).json()
        assert done["new_groups"][0]["reason"] == reason
        assert (await world.get(made)).json()["new_groups"] == done["new_groups"]

    async def test_a_refusal_names_a_device_and_not_its_id(self, world):
        made = await world.grouped(await _plan(world, devices=3))

        def answered(body, _honest):
            gone = ", ".join(body["device_ids"][:2])
            return httpx.Response(422, json={"detail": f"Devices not found: {gone}"})

        world.inventory.on_members = answered
        done = (await world.confirm_all(made)).json()
        refused = ("refused", "Devices not found: leaf-01, leaf-02")
        assert _ends(done) == [(CREATED, [refused] * 3)]

    async def test_a_member_not_known_is_looked_for_at_each_opening(self, world):
        made = await world.grouped(await _plan(world))

        def lost(*_):
            world.inventory.groups["Leaves"]["devices"] = []
            return httpx.ReadTimeout("x")

        world.inventory.on_members = lost
        world.inventory.on_group_read = lambda *_: httpx.Response(503)
        assert _ends((await world.confirm_all(made)).json()) == [(CREATED, [LOST_MEMBER] * 2)]
        world.inventory.on_group_read = None
        first, second = (world.inventory.devices[n]["id"] for n in ("leaf-01", "leaf-02"))
        for inside, ends in (([first], [CREATED, LOST_MEMBER]), ([second], [CREATED, CREATED])):
            world.inventory.groups["Leaves"]["devices"] = inside
            assert _ends((await world.get(made)).json()) == [(CREATED, ends)]
        assert _sent(world).count("members") == 1

    async def test_a_group_not_known_is_looked_for_at_each_opening_and_never_filled_later(
        self, world
    ):
        made = await world.grouped(await _plan(world))
        kept = []

        def lost(*_):
            kept.append(world.inventory.groups.pop("Leaves"))
            return httpx.ReadTimeout("x")

        world.inventory.on_group = lost
        world.inventory.on_groups = lambda *_: httpx.Response(503)
        await world.confirm_all(made)
        not_sent = ("not_tried", groups.GROUP_NOT_KNOWN_TEXT)
        assert _ends((await world.get(made)).json()) == [(LOST_GROUP, [not_sent] * 2)]
        world.inventory.on_groups = None
        assert _ends((await world.get(made)).json()) == [(LOST_GROUP, [not_sent] * 2)]
        world.inventory.groups["Leaves"] = kept[0]
        found = (await world.get(made)).json()
        assert _ends(found) == [(CREATED, [not_sent] * 2)]
        assert found["new_groups"][0]["group_id"] == kept[0]["id"]
        assert (await world.get(made)).json() == found and _member_requests(world) == []

    async def test_another_admin_who_opens_the_plan_learns_the_same(self, world):
        """Whose a group is, is asked of the person who confirmed, and not of the reader."""
        made = await world.grouped(await _plan(world))
        world.inventory.on_group = lambda *_: httpx.ReadTimeout("x")
        world.inventory.on_groups = lambda *_: httpx.Response(503)
        await world.confirm_all(made)
        world.inventory.on_groups = None
        read = (await world.get(made, OTHER_ADMIN)).json()
        assert _ends(read) == [(CREATED, [("not_tried", groups.GROUP_NOT_KNOWN_TEXT)] * 2)]

    async def test_a_group_gets_the_devices_that_were_created(self, world):
        plan = await _plan(world, devices=4)
        made = await world.grouped(plan, _named("None", [3, 4]), _named("Leaves", [1, 2]))
        for name in ("leaf-02", "leaf-03", "leaf-04"):
            world.inventory.store(name, OTHER_ADMIN)
        done = (await world.confirm_all(made)).json()
        not_created = ("not_tried", groups.DEVICE_NOT_CREATED_TEXT)
        assert _ends(done) == [
            (("not_tried", groups.NO_DEVICE_CREATED_TEXT), [not_created] * 2),
            (CREATED, [CREATED, not_created]),
        ]
        assert "None" not in world.inventory.groups
        assert world.inventory.members("Leaves") == ["leaf-01"]

    @pytest.mark.parametrize("end", ["refused", "lost", "not sent", "changed"])
    async def test_after_a_template_that_bears_no_device_nothing_is_tried(self, world, end):
        made = await world.grouped(await _plan(world, creates_template=True))

        def answered(_rows, honest):
            [stored] = world.inventory.templates.values()
            if end == "changed":
                stored["vendor"] = "another"
                return honest
            world.inventory.templates.clear()
            return {
                "refused": httpx.Response(403, json={"detail": "no"}),
                "lost": httpx.ReadTimeout("x"),
                "not sent": httpx.ConnectError("x"),
            }[end]

        world.inventory.on_template_import = answered
        done = (await world.confirm_all(made)).json()
        not_created = ("not_tried", groups.DEVICE_NOT_CREATED_TEXT)
        assert _ends(done) == [(("not_tried", groups.NO_DEVICE_CREATED_TEXT), [not_created] * 2)]
        assert _sent(world) == ["template"] and (await world.get(made)).json() == done

    @pytest.mark.parametrize("end", [httpx.Response(403), httpx.ConnectError("x")])
    async def test_after_devices_that_were_not_created_no_group_is_tried(self, world, end):
        made = await world.grouped(await _plan(world))

        def answered(*_):
            world.inventory.devices.clear()
            return end

        world.inventory.on_import = answered
        done = (await world.confirm_all(made)).json()
        assert _ends(done)[0][0] == ("not_tried", groups.NO_DEVICE_CREATED_TEXT)
        assert _sent(world) == ["devices"]

    async def test_devices_that_are_not_known_are_in_no_group(self, world):
        made = await world.grouped(await _plan(world))

        def lost(*_):
            world.inventory.devices.clear()
            return httpx.ReadTimeout("x")

        world.inventory.on_import = lost
        done = (await world.confirm_all(made)).json()
        assert [o for o, _ in outcomes(done)] == ["not_known"] * 2
        no_group = ("not_tried", groups.NO_GROUP_TEXT)
        assert _ends(done) == [(("not_tried", groups.NO_DEVICE_KNOWN_TEXT), [no_group] * 2)]
        assert _sent(world) == ["devices"]
        world.inventory.store("leaf-01")
        later = (await world.get(made)).json()
        assert outcomes(later)[0] == CREATED and _sent(world) == ["devices"]
        assert _ends(later)[0][0] == ("not_tried", groups.NO_DEVICE_KNOWN_TEXT)

    @pytest.mark.parametrize(
        "answer", [httpx.Response(401), httpx.Response(500), httpx.ReadTimeout("x")]
    )
    async def test_ids_that_cannot_be_read_stop_the_groups(self, world, answer):
        made = await world.grouped(await _plan(world))
        world.inventory.on_list = lambda *_: answer
        done = (await world.confirm_all(made)).json()
        assert _ends(done)[0][0] == ("not_tried", groups.DEVICES_NOT_READ_TEXT)
        assert outcomes(done) == [CREATED, CREATED] and _sent(world) == ["devices"]
        assert (await world.get(made)).json() == done


# --- The template read once more, before the groups ---------------------------------------------


class TestTheTemplateAfterTheDevices:
    @pytest.mark.parametrize("with_groups", [False, True])
    async def test_a_template_that_changed_is_told_and_stops_the_groups(self, world, with_groups):
        made = await _plan(world, creates_template=True)
        if with_groups:
            made = await world.grouped(made)

        def meanwhile(_sent, honest):
            [stored] = world.inventory.templates.values()
            stored["modified_by"] = str(OTHER_ADMIN)
            return honest

        world.inventory.on_import = meanwhile
        done = (await world.confirm_all(made)).json()
        assert done["problem"] == TEMPLATE_CHANGED_MEANWHILE_TEXT
        assert outcomes(done) == [CREATED, CREATED] and _sent(world) == ["template", "devices"]
        if with_groups:
            not_tried = ("not_tried", groups.TEMPLATE_CHANGED_NO_GROUP_TEXT)
            assert _ends(done)[0][0] == not_tried
        assert done["finished_at"] and (await world.get(made)).json() == done

    @pytest.mark.parametrize("creates_template", [False, True])
    async def test_a_template_changed_before_the_devices_leaves_the_groups_untried(
        self, world, creates_template
    ):
        made = await world.grouped(await _plan(world, creates_template=creates_template))

        def touch():
            for stored in (*world.inventory.templates.values(), world.inventory.template):
                stored["updated_at"] = "2030-01-01T00:00:00Z"
                stored["modified_by"] = str(OTHER_ADMIN)

        world.inventory.before_import = touch
        done = (await world.confirm_all(made)).json()
        assert [outcome for outcome, _ in outcomes(done)] == ["refused", "refused"]
        assert _ends(done)[0][0] == ("not_tried", groups.NO_DEVICE_CREATED_TEXT)
        assert done["problem"] == (TEMPLATE_CHANGED_MEANWHILE_TEXT if creates_template else None)
        assert _sent(world)[-1] == "devices" and (await world.get(made)).json() == done

    @pytest.mark.parametrize("creates_template", [False, True])
    async def test_a_template_changed_between_two_devices_refuses_the_rest(
        self, world, creates_template
    ):
        """The import of a plan with groups names the template as it was read, so the rows after
        the change are refused. The groups of a stored template get the devices before it."""
        made = await world.grouped(await _plan(world, creates_template=creates_template))
        read, refusal = [], CHANGED_SINCE.format(name="Leaf")

        def meanwhile(_sent, honest):
            on = [*world.inventory.templates.values(), world.inventory.template][0]
            read.append((on["id"], on["updated_at"]))
            on |= {"updated_at": "2030-01-01T00:00:00Z", "modified_by": str(OTHER_ADMIN)}
            del world.inventory.devices["leaf-02"]
            rows = honest.json()["rows"]
            rows[1] |= {"action": "reject", "reason": refusal}
            return httpx.Response(200, json={"dry_run": False, "rows": rows})

        world.inventory.on_import = meanwhile
        done = (await world.confirm_all(made)).json()
        [sent] = [sent for sent in world.inventory.imports if not sent.dry_run]
        assert [sent.template] == read
        assert outcomes(done) == [CREATED, ("refused", refusal)]
        not_created = ("not_tried", groups.DEVICE_NOT_CREATED_TEXT)
        if creates_template:
            [(group, members)] = _ends(done)
            assert group == ("not_tried", groups.TEMPLATE_CHANGED_NO_GROUP_TEXT)
            assert done["problem"] == TEMPLATE_CHANGED_MEANWHILE_TEXT
            assert members == [("not_tried", groups.NO_GROUP_TEXT), not_created]
        else:
            assert _ends(done) == [(CREATED, [CREATED, not_created])] and done["problem"] is None
            assert world.inventory.members("Leaves") == ["leaf-01"]
        assert (await world.get(made)).json() == done

    async def test_a_stored_template_changed_after_its_devices_stops_no_group(self, world):
        made = await world.grouped(await _plan(world))

        def touch(_sent, honest):
            world.inventory.template["updated_at"] = "2030-01-01T00:00:00Z"
            return honest

        world.inventory.on_import = touch
        done = (await world.confirm_all(made)).json()
        assert _ends(done) == [(CREATED, [CREATED, CREATED])] and done["problem"] is None

    @pytest.mark.parametrize("with_groups", [False, True])
    @pytest.mark.parametrize(
        ("answer", "failure"),
        [
            (httpx.Response(401, json={"detail": "secret-text"}), "HTTPStatusError"),
            (httpx.Response(403, json={"detail": "secret-text"}), "HTTPStatusError"),
            (httpx.Response(500, text="secret-text"), "HTTPStatusError"),
            (httpx.Response(503), "HTTPStatusError"),
            (httpx.ReadTimeout("secret-text"), "ReadTimeout"),
            (httpx.ConnectError("secret-text"), "ConnectError"),
            (httpx.Response(200, json=["secret-text"]), "UpstreamBodyUnusable"),
        ],
    )
    async def test_a_template_that_cannot_be_read_is_told(
        self, world, monkeypatch, caplog, with_groups, answer, failure
    ):
        made = await _plan(world, creates_template=True)
        if with_groups:
            made = await world.grouped(made)

        def meanwhile(_sent, honest):
            world.inventory.template_answer = answer
            return honest

        world.inventory.on_import = meanwhile
        caplog.clear()
        done = (await world.confirm_all(made)).json()
        assert done["problem"] == TEMPLATE_NOT_CHECKED_TEXT
        assert outcomes(done) == [CREATED, CREATED] and _sent(world) == ["template", "devices"]
        [line] = [r for r in caplog.records if r.message == "device_plan_template_not_checked"]
        assert line.error_class == failure
        assert "secret-text" not in json.dumps([vars(r) for r in caplog.records], default=str)
        if with_groups:
            not_tried = ("not_tried", groups.TEMPLATE_UNREAD_NO_GROUP_TEXT)
            assert _ends(done)[0][0] == not_tried

    @pytest.mark.parametrize("end", ["changed", "not read", "as it was"])
    async def test_only_the_last_write_of_a_confirm_makes_the_plan_done(
        self, world, monkeypatch, end
    ):
        made = await world.grouped(await _plan(world, creates_template=True))

        def meanwhile(_sent, honest):
            [stored] = world.inventory.templates.values()
            if end == "changed":
                stored["modified_by"] = str(OTHER_ADMIN)
            if end == "not read":
                world.inventory.template_answer = httpx.Response(500)
            return honest

        world.inventory.on_import, states, write = meanwhile, [], store.store_results

        async def noted(*args, **kwargs):
            plan = await write(*args, **kwargs)
            states.append(plan.state)
            return plan

        monkeypatch.setattr(store, "store_results", noted)
        assert (await world.confirm_all(made)).json()["state"] == "done"
        assert len(states) > 3 and states == ["confirmed"] * (len(states) - 1) + ["done"]

    async def test_the_plan_is_done_only_after_the_last_member_step(self, world):
        made = await world.grouped(await _plan(world, creates_template=True))
        seen = []

        async def read(_body, honest):
            plan = (await world.get(made)).json()
            listed = (await world.client.get("/admin/plans", headers=headers())).json()["items"]
            [item] = [i for i in listed if i["id"] == made["id"]]
            seen.append((plan["state"], plan["finished_at"], item["state"], _ends(plan)[0][0]))
            return honest

        world.inventory.on_group = world.inventory.on_members = read
        world.inventory.on_import = read
        await world.confirm_all(made)
        assert seen == [("confirmed", None, "confirmed", (None, None))] * 3


# --- Stopped, held up, and closed by a reader ---------------------------------------------


class Stop(RuntimeError):
    """The process is gone."""


POINTS = [
    f"{when} {what}"
    for step in ("devices", "group 1", "members 1", "group 2", "members 2")
    for what in (f"the mark of {step}", f"the request of {step}", f"the end of {step}")
    for when in ("before", "after")
]


def _stop_at(monkeypatch, world, point: str) -> None:
    """The process stops right there. Nothing it would have done later is done."""
    when, _, rest = point.partition(" ")
    what, _, step = rest.removeprefix("the ").partition(" of ")

    def stopping(original, is_it):
        async def call(*args, **kwargs):
            if not is_it(*args, **kwargs):
                return await original(*args, **kwargs)
            if when == "after":
                await original(*args, **kwargs)
            raise Stop

        return call

    if what == "mark":
        name = "mark_confirmed" if step == "devices" else "mark_step"
        monkeypatch.setattr(store, name, stopping(getattr(store, name), lambda *a, **_: step in a))
    elif what == "end":
        monkeypatch.setattr(
            store,
            "store_results",
            stopping(store.store_results, lambda *_, ends=None, **__: step in (ends or {})),
        )
    elif step == "devices":
        monkeypatch.setattr(
            inventory,
            "send_import",
            stopping(inventory.send_import, lambda *_, dry_run, **__: not dry_run),
        )
    else:
        kind, number = step.split()
        seen = []

        def is_it(*_args, **_kwargs):
            seen.append(1)
            return len(seen) == int(number)

        name = {"group": "send_group", "members": "send_members"}[kind]
        monkeypatch.setattr(inventory, name, stopping(getattr(inventory, name), is_it))


class TestAConfirmThatStopped:
    @pytest.mark.parametrize("closed_by", ["a reader", "the list", "a second confirm"])
    @pytest.mark.parametrize("point", POINTS)
    async def test_the_words_are_true_against_what_inventory_holds(
        self, world, monkeypatch, point, closed_by
    ):
        made = await world.grouped(await _plan(world), _named("Leaves", [1]), _named("Spare", [2]))
        with monkeypatch.context() as patched:
            _stop_at(patched, world, point)
            with pytest.raises(Stop):
                await world.confirm_all(made)
        if point == "before the mark of devices":
            assert (await world.get(made)).json()["state"] == "open"
            assert _sent(world) == []
            return
        sent = _sent(world)
        assert (await world.get(made)).json()["state"] == "confirmed"
        await let_time_pass(AsyncSessionLocal, made, PAST_EVERY_STEP)
        # The stand-in's clock runs a second ahead, and the record went back: both are since.
        if closed_by == "the list":
            await world.client.get("/admin/plans", headers=headers())
        elif closed_by == "a second confirm":
            await world.confirm_all(made)
        read = (await world.get(made)).json()
        assert read["state"] == "done" and read["finished_at"]
        assert _sent(world) == sent
        marked = read_steps((await _stored(made)).steps)
        for number, (group, members) in enumerate(_ends(read), start=1):
            name = made["new_groups"][number - 1]["name"]
            is_stored = name in world.inventory.groups
            inside = world.inventory.members(name) if is_stored else []
            assert (group[0] == "created") is is_stored
            assert (group[0] == "not_tried") is (f"group {number}" not in marked)
            [member] = members
            assert (member[0] == "created") is (len(inside) == 1)
            assert (member[0] == "not_tried") is (f"members {number}" not in marked)
            assert group[0] == "created" or group[1]
            assert member[0] == "created" or member[1]
        assert (await world.get(made)).json() == read

    async def test_a_reader_that_closed_the_plan_ends_the_confirm(self, world, monkeypatch):
        """The mark and the close exclude each other: no later step is sent."""
        made = await world.grouped(await _plan(world), _named("Leaves", [1]), _named("Spare", [2]))

        async def read_late(_body, honest):
            await let_time_pass(AsyncSessionLocal, made, PAST_EVERY_STEP)
            assert (await world.get(made)).json()["state"] == "done"
            return honest

        world.inventory.on_group = read_late
        done = (await world.confirm_all(made)).json()
        assert _sent(world) == ["devices", "group"]
        assert _ends(done) == [
            (CREATED, [("not_tried", groups.MEMBER_NOT_REACHED_TEXT)]),
            (STOPPED_GROUP, [("not_tried", groups.NO_GROUP_TEXT)]),
        ]
        assert (await world.get(made)).json() == done

    @pytest.mark.parametrize("step", ["group 1", "members 1"])
    async def test_a_step_held_up_past_its_time_sends_nothing(self, world, monkeypatch, step):
        made = await world.grouped(await _plan(world))
        mark = store.mark_step

        async def late(db, plan_id, name, *, seconds):
            deadline = await mark(db, plan_id, name, seconds=seconds)
            return deadline - seconds - 1 if name == step else deadline

        monkeypatch.setattr(store, "mark_step", late)
        done = (await world.confirm_all(made)).json()
        held_up = ("not_tried", HELD_UP_TEXT)
        if step == "group 1":
            assert _ends(done) == [(held_up, [("not_tried", groups.NO_GROUP_TEXT)] * 2)]
            assert _sent(world) == ["devices"]
        else:
            assert _ends(done) == [(CREATED, [held_up] * 2)]
            assert _sent(world) == ["devices", "group"]

    @pytest.mark.parametrize(("seconds", "limit"), [(0.05, 600), (600, 0.05)])
    async def test_a_request_ends_by_the_steps_time_or_its_own(
        self, world, monkeypatch, seconds, limit
    ):
        monkeypatch.setattr(inventory, "GROUP_TIMEOUT_SECONDS", limit)
        arrived = asyncio.Event()

        async def never(*_):
            arrived.set()
            await asyncio.Event().wait()

        world.inventory.on_group = never
        group = groups.PlannedGroup("x", None, [1])
        deadline = asyncio.get_running_loop().time() + seconds
        async with asyncio.timeout(60):
            end = await inventory.send_group(token(), group, deadline=deadline)
        # It left, so it is never called held up.
        assert arrived.is_set() and type(end) is TimeoutError

    async def test_the_time_of_each_step_covers_its_request_and_what_follows_it(self, world):
        made = await world.grouped(await _plan(world, creates_template=True))
        await world.confirm_all(made)
        steps = read_steps((await _stored(made)).steps)
        seconds = {n: (s.runs_until - s.sent_at).total_seconds() for n, s in steps.items()}
        assert seconds == {"template": 150, "devices": 210, "group 1": 90, "members 1": 90}
        assert inventory.GROUP_TIMEOUT_SECONDS + group_steps.READ_DEADLINE_SECONDS == 90


# --- What carries no group over -----------------------------------------------------------------


class TestNoOtherRouteCarriesAGroup:
    async def test_refine_leaves_the_groups_out(self, world):
        for creates_template in (False, True):
            made = await world.grouped(await _plan(world, creates_template=creates_template))
            path = f"/admin/plans/{made['id']}/refine"
            resp = await world.client.post(path, json={"remark": "x"}, headers=headers())
            assert resp.status_code == 201
            refined = resp.json()
            assert "new_groups" not in refined and "groups" not in refined
            assert refined["from_plan_id"] == made["id"]
            await world.confirm_all(refined)
            assert world.inventory.group_writes == []
            world.inventory.devices.clear()

    async def test_devices_drafted_on_its_template_leave_the_groups_out(self, world):
        made = await world.grouped(await _plan(world, creates_template=True))
        resp = await world.draft_on(made)
        assert resp.status_code == 201 and "new_groups" not in resp.json()

    @pytest.mark.parametrize("creates_template", [False, True])
    async def test_again_plans_devices_and_no_group(self, world, creates_template):
        made = await world.grouped(await _plan(world, creates_template=creates_template))
        assert _refusal(await world.again(made)) == (409, "plan_not_finished")
        world.inventory.store("leaf-02", OTHER_ADMIN)
        await world.confirm_all(made)
        del world.inventory.devices["leaf-02"]
        world.inventory.group_writes.clear()
        resp = await world.again(made)
        assert resp.status_code == 201
        rest = resp.json()
        assert "new_groups" not in rest and [r["name"] for r in rest["rows"]] == ["leaf-02"]
        await world.confirm_all(rest)
        assert world.inventory.group_writes == []
        assert world.inventory.members("Leaves") == ["leaf-01"]

    async def test_again_has_nothing_to_plan_when_only_a_group_was_refused(self, world):
        made = await world.grouped(await _plan(world))
        world.inventory.store_group("Leaves", OTHER_ADMIN)
        assert _ends((await world.confirm_all(made)).json())[0][0] == TAKEN
        assert _refusal(await world.again(made)) == (409, "nothing_left")


@pytest.mark.parametrize("count", [1, 5])
async def test_five_hundred_devices_in_one_group_and_in_five(world, count):
    """Each request holds at most 500 ids, every device once, in its own group."""
    names = [f"leaf-{n:03}" for n in range(1, 501)]
    table = "name,ip\n" + "".join(f"{name},10.0.0.1\n" for name in names)
    sent = form(table, mapping=mapped(1, ip=2), header_line="1")
    resp = await world.client.post("/admin/plans/table", **sent)
    assert resp.status_code == 201, resp.text
    share = 500 // count
    given = [
        _named(f"G{n}", "all" if count == 1 else list(range(n * share + 1, (n + 1) * share + 1)))
        for n in range(count)
    ]
    plan = resp.json()
    made = await world.grouped(plan, *given)
    assert made["source_table"] == plan["source_table"] and made["rows"] == plan["rows"]
    done = (await world.confirm_all(made)).json()
    assert done["outcomes"] == {"created": 500}
    assert all(group == CREATED and members == [CREATED] * share for group, members in _ends(done))
    assert [name for n in range(count) for name in world.inventory.members(f"G{n}")] == names
