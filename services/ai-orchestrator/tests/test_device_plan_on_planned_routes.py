"""Devices on the template a plan creates, through the real app (ADR 0020, issue #2622).

They are drafted, rehearsed, and stored on the template the person reviewed and on no other;
a field the person called a secret is a password field in every part; the confirm has two steps,
the second one sent only on the template the first one created; each end of the two, stopped ones
too, is told truly; and what is left is planned again without creating the template twice.

Inventory is the stand-in of `_plan_world.py`, and inventory's own code judges such plans in
`tests/unit/test_planned_template_parity.py`. What needs PostgreSQL is in
`test_device_plans_live_pg.py`. The ends of the template alone are in
`test_device_plan_template_routes.py`.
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
from app.services import device_plan_flow as flow
from app.services import device_plan_inventory as inventory
from app.services import device_plan_store as store
from app.services.device_plan import PlanContent, fingerprint
from app.services.device_plan_bodies import _STAND_IN
from app.services.device_plan_results import (
    CHANGED_EXISTING_TEXT,
    DATABASE_UNAVAILABLE_REASON,
    HELD_UP_TEXT,
    LOST_ANSWER_TEXT,
    NOT_REACHED_TEXT,
    NOT_REHEARSED_TEXT,
    NOT_SENT_TEXT,
)
from app.services.device_plan_steps import DEVICES, TEMPLATE, read_steps
from app.services.device_plan_template import PlannedTemplate, import_row
from app.services.device_plan_template_ends import (
    TEMPLATE_CHANGED_MEANWHILE_TEXT,
    TEMPLATE_NOT_AS_REVIEWED_TEXT,
    TEMPLATE_UNREAD_TEXT,
)
from sqlalchemy import func, select, update

from tests._plan_world import (
    ADMIN,
    CHANGED_SINCE,
    DRIVER_ID,
    GONE_SINCE,
    OTHER_ADMIN,
    TEMPLATE_ID,
    TYPED,
    device,
    given_field,
    given_template,
    headers,
    let_time_pass,
    make_world,
    outcomes,
)
from tests._tables import columns_form, form, mapped

NAME = given_template()["name"]
TAKEN = f"Template with name '{NAME}' already exists"
CREATED = ("created", None)
STEP = inventory.IMPORT_TIMEOUT_SECONDS
TEMPLATE_STEP = STEP + flow.SETTLE_DEADLINE_SECONDS
TABLE = "name,ip\nleaf-01,10.0.0.1\nleaf-02,10.0.0.2\n"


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


async def _every_row_as_text() -> str:
    async with AsyncSessionLocal() as db:
        plans = (await db.execute(select(DevicePlan))).scalars().all()
        return json.dumps(
            [{c.key: getattr(p, c.key) for c in DevicePlan.__table__.columns} for p in plans],
            default=str,
        )


def _on(plan: dict, text: str = TABLE, **parts) -> dict:
    """The form of a table whose devices go on the template `plan` creates."""
    parts = {"mapping": mapped(1, ip=2), "header_line": "1", **parts}
    return form(text, plan_id=plan["id"], **parts)


# --- On the reviewed template, and on no other ------------------------------------------------


async def _from_a_text(world, plan):
    return await world.draft_on(plan)


async def _from_a_table(world, plan):
    return await world.client.post("/admin/plans/table", **_on(plan))


async def _from_a_mapped_table(world, plan):
    world.model.answer = {**mapped(1, ip=2), "explanation": "x"}
    return await world.client.post("/admin/plans/table", **_on(plan, mapping=None))


async def _by_a_remark(world, plan):
    first = (await world.draft_on(plan)).json()
    world.inventory.template_bodies.clear()
    world.inventory.requests.clear()
    path = f"/admin/plans/{first['id']}/refine"
    return await world.client.post(path, json={"remark": "10.0.0.9"}, headers=headers())


WAYS = [_from_a_text, _from_a_table, _from_a_mapped_table, _by_a_remark]


@pytest.mark.parametrize("way", WAYS)
async def test_devices_are_drafted_and_rehearsed_on_the_template_the_plan_creates(world, way):
    base = await world.template_plan()
    world.inventory.template_bodies.clear()
    world.inventory.requests.clear()
    resp = await way(world, base)
    assert resp.status_code == 201, resp.text
    plan, kept = resp.json(), await _stored(resp.json())
    stored = (await _stored(base)).new_template
    assert (kept.template_id, kept.template_updated_at, kept.template_name) == (None, None, NAME)
    assert kept.new_template == stored and plan["new_template"] == base["new_template"]
    assert plan["fields"] == base["fields"]
    assert (plan["creates_template"], plan["topology_type"]) == (True, "PHYSICAL")
    assert (plan["state"], plan["devices"], plan["refused"]) == ("open", 2, 0)
    # One request to inventory: the template in its whole planned form, and the devices on it.
    row = import_row(PlannedTemplate.read(stored))
    items = [
        {
            "name": name,
            "template_name": NAME,
            "topology_type": "PHYSICAL",
            "field_data": {"ip": address, "password": _STAND_IN},
        }
        for name, address in (("leaf-01", "10.0.0.1"), ("leaf-02", "10.0.0.2"))
    ]
    both = {"templates": [row], "devices": items}
    assert world.inventory.template_bodies == [("/import/rehearsal", both)]
    assert [r.url.path for r in world.inventory.requests] == ["/import/rehearsal"]
    assert not world.inventory.imports and not world.inventory.templates
    # The one it was made from stays as it was.
    assert (await world.get(base)).json() == base
    if way is not _by_a_remark:
        assert plan["from_plan_id"] == base["id"]


@pytest.mark.parametrize("way", WAYS)
async def test_a_stored_template_of_the_name_is_never_drafted_on(world, way):
    """Inventory holds one of the name, with other fields: no plan, and nothing of it is asked
    for, shown to the model, or kept."""
    base = await world.template_plan()
    first = (await world.draft_on(base)).json()
    other = [{"name": "A", "fields": [{"key": "their_field", "label": "x", "type": "string"}]}]
    world.inventory.store_template({"name": NAME, "sections": other}, OTHER_ADMIN)
    world.inventory.requests.clear()
    if way is _by_a_remark:
        path = f"/admin/plans/{first['id']}/refine"
        resp = await world.client.post(path, json={"remark": "x"}, headers=headers())
    else:
        resp = await way(world, base)
    assert _refusal(resp) == (422, "template_refused")
    assert resp.json()["detail"]["message"].endswith(f": {TAKEN}")
    assert [r.url.path for r in world.inventory.requests] == ["/import/rehearsal"]
    assert "their_field" not in world.model.sent() and await _count() == 2


async def test_the_name_and_the_topology_type_are_the_same_in_every_request(world):
    """A cloud plan, and a name with a space at its end, which inventory keeps."""
    name = f"{NAME} "
    base = await world.template_plan(name=name)
    plan = (await world.draft_on(base, topology_type="CLOUD")).json()
    assert (plan["template_name"], plan["topology_type"]) == (name, "CLOUD")
    assert (await world.confirm_all(plan)).json()["outcomes"] == {"created": 2}
    _path, rehearsed = world.inventory.template_bodies[1]
    [write] = world.inventory.writes
    for items in (rehearsed["devices"], write.items):
        assert [(i["template_name"], i["topology_type"]) for i in items] == [(name, "CLOUD")] * 2


async def test_a_line_with_too_many_cells_is_not_rehearsed_on_a_planned_template(world):
    base = await world.template_plan()
    table = "name,ip\nleaf-01,10.0.0.1\nleaf-02,10.0.0.2,more\nleaf-03,10.0.0.3\n"
    resp = await world.client.post("/admin/plans/table", **_on(base, table, separator="comma"))
    assert resp.status_code == 201, resp.text
    assert [bool(row["refused"]) for row in resp.json()["rows"]] == [False, True, False]
    _path, rehearsed = world.inventory.template_bodies[-1]
    assert [item["name"] for item in rehearsed["devices"]] == ["leaf-01", "leaf-03"]


async def test_another_persons_confirmed_plan_is_no_basis(world):
    """Every admin may read it, and only its own person drafts on it."""
    plan = await world.plan_of_both()
    assert (await world.confirm_all(plan)).status_code == 200
    assert (await world.get(plan, OTHER_ADMIN)).status_code == 200
    resp = await world.client.post(
        f"/admin/plans/{plan['id']}/devices",
        json={"topology_type": "PHYSICAL", "text": "x"},
        headers=headers(person=OTHER_ADMIN),
    )
    assert _refusal(resp) == (404, "plan_not_found")


async def test_a_table_the_model_would_map_is_refused_for_its_plan_before_the_quota(
    world, monkeypatch
):
    plan = await world.plan_of_both()
    assert (await world.confirm_all(plan)).status_code == 200

    async def no_quota(*_):
        raise AssertionError("the quota was read")

    monkeypatch.setattr(flow.usage_repo, "enforce_quota", no_quota)
    resp = await world.client.post("/admin/plans/table", **_on(plan, mapping=None))
    assert _refusal(resp) == (409, "plan_not_open")


async def test_a_template_planned_anew_has_no_devices_of_the_one_before(world):
    """The one way to change a template. Its devices are drafted again, on its own fields."""
    before = await world.plan_of_both()
    fields = [given_field("serial", required=True)]
    after = await world.template_plan(name="Other", sections=[{"name": "A", "fields": fields}])
    assert (after["rows"], after["devices"], after["from_plan_id"]) == ([], 0, None)
    world.model.answer = {"devices": [device("leaf-01", ip="10.0.0.1")]}
    assert _refusal(await world.draft_on(after)) == (502, "answer_unreadable")
    world.model.answer = {"devices": [device("leaf-01", serial="S1")]}
    plan = (await world.draft_on(after)).json()
    assert [row["values"] for row in plan["rows"]] == [{"serial": "S1"}]
    assert (await world.get(before)).json() == before


NO_BASIS = {
    "another person's": (404, "plan_not_found"),
    "none": (404, "plan_not_found"),
    "past its day": (404, "plan_not_found"),
    "being written": (409, "plan_not_open"),
    "done": (409, "plan_not_open"),
}
# Of these a refinement has nothing to say: it refines the first, and the second has no devices.
NO_BASIS_TO_DRAFT_ON = {
    "on a stored template": (409, "plan_creates_no_template"),
    "no device can be made of it": (422, "template_not_usable"),
}


@pytest.mark.parametrize(
    "route, case",
    [
        *((r, case) for r in ("devices", "table", "table/columns", "refine") for case in NO_BASIS),
        *((r, c) for r in ("devices", "table", "table/columns") for c in NO_BASIS_TO_DRAFT_ON),
    ],
)
async def test_a_plan_no_device_can_be_drafted_on_is_refused_before_anything_is_asked(
    world, monkeypatch, route, case
):
    world.inventory.store("leaf-01")
    plan = await world.plan_of_both()
    if case == "on a stored template":
        plan = await world.plan()
    elif case == "no device can be made of it":
        plan = await world.template_plan(name="T", vendor="unknown")
    elif case == "past its day":
        async with AsyncSessionLocal() as db:
            await db.execute(update(DevicePlan).values(created_at=datetime(2026, 1, 1)))
            await db.commit()
    elif case in ("being written", "done"):
        async with AsyncSessionLocal() as db:
            state = "done" if case == "done" else "confirmed"
            where = DevicePlan.id == uuid.UUID(plan["id"])
            await db.execute(update(DevicePlan).where(where).values(state=state))
            await db.commit()
    elif case == "none":
        plan = {**plan, "id": str(uuid.uuid4())}
    person = OTHER_ADMIN if case == "another person's" else ADMIN
    asked, kept = len(world.inventory.requests), await _count()
    calls = len(world.model.calls)

    async def no_quota(*_):
        raise AssertionError("the quota was read")

    monkeypatch.setattr(flow.usage_repo, "enforce_quota", no_quota)
    sent = {"headers": headers(person=person)}
    if route.startswith("table"):
        made = columns_form if route == "table/columns" else form
        parts = {} if route == "table/columns" else {"mapping": mapped(1, ip=2)}
        sent = {
            **made(TABLE, plan_id=plan["id"], header_line="1", **parts),
            **sent,
        }
        path = f"/admin/plans/{route}"
    else:
        path = f"/admin/plans/{plan['id']}/{route}"
        body = {"topology_type": "PHYSICAL", "text": "x"}
        sent["json"] = {"remark": "x"} if route == "refine" else body
    said = (NO_BASIS | NO_BASIS_TO_DRAFT_ON)[case]
    assert _refusal(await world.client.post(path, **sent)) == said
    assert len(world.inventory.requests) == asked and await _count() == kept
    assert len(world.model.calls) == calls


@pytest.mark.parametrize("way", WAYS)
async def test_a_draft_on_a_planned_template_counts_against_the_day(world, monkeypatch, way):
    """Where the model is asked: refused before it with the day's tokens used up, and booked as
    soon as it answered, also when no plan came of it."""
    base = await world.template_plan()
    first = (await world.draft_on(base)).json()
    world.inventory.on_template_rehearsal = lambda *_: httpx.Response(500)
    monkeypatch.setattr(config_module.settings, "ai_daily_token_quota", 900)

    async def ask():
        if way is _by_a_remark:
            path = f"/admin/plans/{first['id']}/refine"
            return await world.client.post(path, json={"remark": "x"}, headers=headers())
        return await way(world, base)

    assert _refusal(await ask()) == (502, "list_not_checked")
    asked = len(world.model.calls), len(world.inventory.requests)
    if way is _from_a_table:
        assert asked[0] == 1 and _refusal(await ask()) == (502, "list_not_checked")
        return
    assert (await ask()).status_code == 429
    assert (len(world.model.calls), len(world.inventory.requests)) == asked


@pytest.mark.parametrize("route", ["table", "table/columns"])
@pytest.mark.parametrize("named", ["neither", "both"])
async def test_a_table_is_read_for_one_template_and_never_for_two(world, route, named):
    plan = await world.template_plan()
    asked = len(world.inventory.requests)
    made = form if route == "table" else columns_form
    sent = made(TABLE, header_line="1")
    if named == "both":
        sent["data"]["plan_id"] = plan["id"]
    else:
        del sent["data"]["template_id"]
    resp = await world.client.post(f"/admin/plans/{route}", **sent)
    assert _refusal(resp) == (422, "template_or_plan")
    assert len(world.inventory.requests) == asked and not world.model.calls


async def test_the_columns_of_a_table_are_shown_for_the_planned_template(world):
    """Held back by the planned template's own password fields, whatever they are called."""
    fields = [given_field("ip"), {**given_field("site"), "label": "Site code", "secret": True}]
    plan = await world.template_plan(sections=[{"name": "A", "fields": fields}])
    asked = len(world.inventory.requests)
    sent = columns_form("name,Site Code,ip\na,b,c\n", plan_id=plan["id"], header_line="1")
    resp = await world.client.post("/admin/plans/table/columns", **sent)
    assert resp.status_code == 200, resp.text
    held = [column["held_back"] for column in resp.json()["columns"]]
    assert held == [None, "password_field", None]
    assert len(world.inventory.requests) == asked and not world.model.calls


async def test_a_plan_of_a_table_on_a_planned_template_is_not_refined(world):
    plan = (await _from_a_table(world, await world.template_plan())).json()
    path = f"/admin/plans/{plan['id']}/refine"
    resp = await world.client.post(path, json={"remark": "x"}, headers=headers())
    assert _refusal(resp) == (409, "made_from_a_table")


# --- The rehearsal of both --------------------------------------------------------------------


async def test_a_row_the_rehearsal_refused_leaves_its_name_to_a_later_one(world):
    """A refused row creates nothing, so a later row reads `create` under its name. The confirm
    sends the accepted rows alone, and inventory says the same of them."""
    world.inventory.store("old-1", OTHER_ADMIN)
    rows = [
        device("leaf-01"),
        device("leaf-01", ip="10.0.0.1"),
        device("leaf-01", ip="10.0.0.2"),
        device("old-1", ip="10.0.0.3"),
        device("", ip="10.0.0.4"),
    ]
    world.model.answer = {"devices": rows}
    plan = await world.plan_of_both()
    assert [row["refused"] for row in plan["rows"]] == [
        "Required field missing: ip",
        None,
        "Device with name 'leaf-01' already exists",
        "Device with name 'old-1' already exists",
        "missing required field: name",
    ]
    done = (await world.confirm_all(plan)).json()
    [sent] = world.inventory.writes
    assert [item["field_data"]["ip"] for item in sent.items] == ["10.0.0.1"]
    assert [row["result"] for row in done["rows"]] == ["not_tried", "created"] + ["not_tried"] * 3
    assert world.inventory.devices["leaf-01"]["field_data"]["ip"] == "10.0.0.1"


def _rows(*actions, **row):
    """A rehearsal's rows for the two drafted devices."""
    made = [
        {"row": n, "identity": f"leaf-0{n + 1}", "action": a[0], "reason": a[1]}
        for n, a in enumerate(actions)
    ]
    made[-1] |= row
    return made


YES = ("create", None)
BUSY = ("reject", DATABASE_UNAVAILABLE_REASON)
# What the rehearsal says of the template and of the two devices on it: the reasons the rows
# keep, or the refusal. `None` leaves inventory's honest answer for that half.
BOTH_HALVES = {
    "both good": (None, None, [None, None]),
    "a device refused": (None, _rows(YES, ("reject", "no")), [None, "no"]),
    "a device not judged": (None, _rows(BUSY, YES), [NOT_REHEARSED_TEXT, None]),
    "every device refused": (None, _rows(("reject", "a"), ("reject", "b")), ["a", "b"]),
    "the template refused, the devices with it": (
        ("reject", TAKEN),
        _rows(*[("reject", f"its template '{NAME}' was refused in the same file")] * 2),
        (422, "template_refused"),
    ),
    "the template refused, the devices not": (("reject", "no"), None, (422, "template_refused")),
    "the template not judged": (BUSY, None, (502, "list_not_checked")),
    "the template updated": (("update", None), None, (502, "create_only_not_honored")),
    "a device updated": (None, _rows(YES, ("update", None)), (502, "create_only_not_honored")),
    "a device skipped": (None, _rows(("skip", None), YES), (502, "create_only_not_honored")),
    "one device left out": (None, _rows(YES), (502, "list_not_checked")),
    "another device": (None, _rows(YES, YES, identity="x"), (502, "list_not_checked")),
    "devices out of order": (None, _rows(YES, YES)[::-1], (502, "list_not_checked")),
    "no devices": (None, [], (502, "list_not_checked")),
    "no reason": (None, _rows(YES, ("reject", " ")), (502, "list_not_checked")),
}


@pytest.mark.parametrize("way", [_from_a_text, _from_a_table])
@pytest.mark.parametrize("of_template, of_devices, said", BOTH_HALVES.values(), ids=BOTH_HALVES)
async def test_no_plan_is_made_unless_both_halves_were_judged(
    world, way, of_template, of_devices, said
):
    base = await world.template_plan()

    def answer(_body, honest):
        both = honest.json()
        if of_template:
            action, reason = of_template
            both["templates"]["rows"][0] |= {"action": action, "reason": reason}
        if of_devices is not None:
            both["devices"]["rows"] = of_devices
        return httpx.Response(200, json=both)

    world.inventory.on_template_rehearsal = answer
    resp = await way(world, base)
    if isinstance(said, tuple):
        assert _refusal(resp) == said and await _count() == 1
        assert "o plan was made" in resp.json()["detail"]["message"]
        return
    plan = resp.json()
    assert [row["refused"] for row in plan["rows"]] == said
    assert plan["refused"] == sum(reason is not None for reason in said)


@pytest.mark.parametrize(
    "end", [httpx.ReadTimeout("x"), httpx.Response(500), httpx.Response(401), httpx.Response(409)]
)
async def test_a_rehearsal_without_an_answer_makes_no_plan(world, end):
    """It holds the planned names while it runs, and can wait for its turn until it is given up."""
    base = await world.template_plan()
    world.inventory.on_template_rehearsal = lambda *_: end
    resp = await world.draft_on(base)
    assert _refusal(resp) == (502, "list_not_checked") and await _count() == 1
    assert "The template with its devices could not be checked" in resp.text


# --- A field the person called a secret -------------------------------------------------------

KINDS = ["string", "number", "boolean", "dropdown", "password"]
SECRET_LABEL, CELL = "Site code", "cell-cred-77aa"


def _with_site(kind: str, is_secret: bool) -> list[dict]:
    """A template of an address and one field of `kind`, answered."""
    options = {"options": ["x", CELL]} if kind == "dropdown" and not is_secret else {}
    site = {"key": "site", "label": SECRET_LABEL, "type": kind, "required": True, **options}
    fields = [given_field("ip"), {**site, "secret": is_secret}]
    return [{"name": "Login", "fields": fields}]


@pytest.mark.parametrize("kind", KINDS)
async def test_a_field_called_a_secret_is_a_password_field_in_every_part(
    world, kind, caplog, capfd
):
    """Whatever its kind was: the draft, the mask of a refinement, the columns, the mapping, the
    values for every row, the review, the rehearsal, and the confirm."""
    base = await world.template_plan(sections=_with_site(kind, True))
    [_, site] = base["fields"]
    assert (site["type"], site["options"], site["default"]) == ("password", None, None)
    world.model.answer = {"devices": [device("leaf-01", ip="10.0.0.1")]}
    plan = (await world.draft_on(base)).json()
    # No value under it is taken from the model, and the row waits for the person.
    assert plan["rows"][0]["waits_for"] == ["site"]
    world.model.answer = {"devices": [device("leaf-01", Site=CELL)]}
    assert _refusal(await world.draft_on(base)) == (502, "answer_held_a_password")
    world.model.answer = {"devices": [device("leaf-02", ip="10.0.0.2")]}
    path = f"/admin/plans/{plan['id']}/refine"
    refined = await world.client.post(path, json={"remark": "leaf-02"}, headers=headers())
    assert refined.status_code == 201
    # A table: its column is held back, and cannot be mapped or filled by hand.
    table = f"name,{SECRET_LABEL},ip\nleaf-03,{CELL},10.0.0.3\n"
    world.model.answer = {**mapped(1, ip=3), "explanation": ""}
    from_table = await world.client.post("/admin/plans/table", **_on(base, table, mapping=None))
    assert from_table.status_code == 201, from_table.text
    used = [column["use"] for column in from_table.json()["source_table"]["columns"]]
    assert used == ["used", "held_back", "used"]
    for parts in ({"mapping": mapped(1, site=2)}, {"fill": {"site": CELL}}):
        refused = await world.client.post("/admin/plans/table", **_on(base, table, **parts))
        assert _refusal(refused) == (422, "mapping_not_usable") and CELL not in refused.text
    world.model.answer = {**mapped(1, site=2), "explanation": ""}
    guessed = await world.client.post("/admin/plans/table", **_on(base, table, mapping=None))
    assert _refusal(guessed) == (502, "mapping_unreadable")

    missing = await world.confirm_all(plan, passwords={})
    assert _refusal(missing) == (422, "password_missing")
    assert not world.inventory.template_writes
    done = await world.confirm_all(plan, passwords={"site": TYPED})
    assert done.json()["outcomes"] == {"created": 1}

    sent = world.model.sent()
    for hidden in ('"site"', SECRET_LABEL, CELL, TYPED):
        assert hidden not in sent, hidden
    # In the one request that writes the devices, and in nothing else HERD sent, kept, or said.
    [write] = world.inventory.writes
    assert write.items[0]["field_data"] == {"ip": "10.0.0.1", "site": TYPED}
    others = [r for r in world.inventory.requests if r.content and r.url.path != "/devices/import"]
    assert others and not any(TYPED.encode() in r.content for r in others)
    rehearsed = [body for path, body in world.inventory.template_bodies if "rehearsal" in path]
    values = {d["field_data"]["site"] for body in rehearsed for d in body["devices"]}
    assert values == {_STAND_IN}
    out, err = capfd.readouterr()
    said = done.text + caplog.text + out + err + await _every_row_as_text()
    assert TYPED not in said and CELL not in said and _STAND_IN not in said


@pytest.mark.parametrize("kind, cell", [("string", CELL), ("dropdown", CELL), ("number", "22")])
async def test_a_field_called_no_secret_is_an_ordinary_value(world, kind, cell):
    """The other direction, for the same label: it is asked for, kept, and sent."""
    base = await world.template_plan(sections=_with_site(kind, False))
    value = 22 if kind == "number" else cell
    world.model.answer = {"devices": [device("leaf-01", ip="10.0.0.1", site=value)]}
    plan = (await world.draft_on(base, f"leaf-01 10.0.0.1 {cell}")).json()
    assert plan["rows"][0]["values"]["site"] == value and plan["rows"][0]["waits_for"] == []
    assert '"site"' in world.model.sent() and SECRET_LABEL in world.model.sent()
    table = f"name,{SECRET_LABEL},ip\nleaf-02,{cell},10.0.0.3\n"
    world.model.answer = {**mapped(1, ip=3, site=2), "explanation": ""}
    from_table = await world.client.post("/admin/plans/table", **_on(base, table, mapping=None))
    assert from_table.json()["rows"][0]["values"]["site"] == value
    done = (await world.confirm_all(plan, passwords={})).json()
    assert done["outcomes"] == {"created": 1}
    assert world.inventory.writes[0].items[0]["field_data"] == {"ip": "10.0.0.1", "site": value}
    typed = await world.confirm_all(from_table.json(), passwords={"site": TYPED})
    assert _refusal(typed) == (422, "unknown_password_field")


# --- The two steps of the confirm -------------------------------------------------------------


@pytest.mark.parametrize("way", WAYS)
async def test_a_confirm_creates_the_template_and_then_the_devices_on_it(world, way):
    plan = (await way(world, await world.template_plan())).json()
    row = import_row(PlannedTemplate.read((await _stored(plan)).new_template))
    world.inventory.requests.clear()
    world.inventory.template_bodies.clear()
    own = {"2": {"password": "own-cred"}}
    done = (await world.confirm_all(plan, row_passwords=own)).json()
    assert (done["state"], done["problem"]) == ("done", None) and done["finished_at"]
    assert outcomes(done) == [CREATED] * 2 and done["outcomes"] == {"created": 2}
    made = world.inventory.templates[NAME]
    assert done["new_template"]["result"] == "created" and done["new_template"]["reason"] is None
    assert done["new_template"]["template_id"] == made["id"]
    assert world.inventory.template_bodies == [("/templates/import", [row])]
    [write] = world.inventory.writes
    assert write.create_only == "true"
    assert write.items == [
        {
            "name": row["name"],
            "template_name": NAME,
            "topology_type": "PHYSICAL",
            "field_data": {**row["values"], "password": typed},
        }
        for row, typed in zip(plan["rows"], (TYPED, "own-cred"), strict=True)
    ]
    assert {d["template_id"] for d in world.inventory.devices.values()} == {made["id"]}
    # In this order, each once: what the plan stands on, the template, its read-back, the devices,
    # and the template once more.
    assert [r.url.path for r in world.inventory.requests] == [
        f"/drivers/{DRIVER_ID}",
        "/templates/import",
        "/templates",
        "/devices/import",
        f"/templates/{made['id']}",
    ]
    bearers = {r.headers["authorization"] for r in world.inventory.requests}
    assert len(bearers) == 1 and not any(
        "x-internal-token" in r.headers for r in world.inventory.requests
    )
    for resp in (await world.get(plan), await world.confirm_all(plan)):
        assert resp.json() == done
    assert (await world.get(plan, OTHER_ADMIN)).json() == {**done, "mine": False}
    assert len(world.inventory.requests) == 5


@pytest.mark.parametrize(
    "writes",
    [
        None,
        {"template": 1, "devices": 0, "groups": 0},
        {"template": 0, "devices": 2, "groups": 0},
        {"template": 1, "devices": 1, "groups": 0},
        {"template": 1, "devices": 3, "groups": 0},
        {"template": 2, "devices": 2, "groups": 0},
        {"template": 1, "devices": 2, "groups": 1},
    ],
)
async def test_a_confirm_that_does_not_name_both_writes_nothing(world, writes):
    """Three devices, one of them refused, count as the two that would be sent."""
    world.inventory.store("leaf-03", OTHER_ADMIN)
    names = ["leaf-01", "leaf-02", "leaf-03"]
    world.model.answer = {"devices": [device(name, ip="10.0.0.1") for name in names]}
    plan = await world.plan_of_both()
    asked = len(world.inventory.requests)
    resp = await world.confirm(plan, writes=writes)
    assert _refusal(resp) == (409, "not_all_shown")
    assert "creates 1 new template and 2 devices," in resp.json()["detail"]["message"]
    assert len(world.inventory.requests) == asked and (await _stored(plan)).state == "open"
    assert (await world.confirm_all(plan)).json()["outcomes"] == {"created": 2, "not_tried": 1}


@pytest.mark.parametrize(
    "typed, code",
    [
        ({"passwords": {}}, "password_missing"),
        ({"passwords": {"password": ""}}, "password_missing"),
        ({"passwords": {"password": TYPED, "ip": "x"}}, "unknown_password_field"),
        ({"row_passwords": {"3": {"password": "x"}}}, "unknown_password_field"),
    ],
)
async def test_the_passwords_are_judged_before_the_template_is_written(world, typed, code):
    plan = await world.plan_of_both()
    assert _refusal(await world.confirm_all(plan, **typed)) == (422, code)
    assert not world.inventory.template_writes and (await _stored(plan)).state == "open"


async def test_a_plan_whose_every_device_was_refused_creates_its_template_alone(world):
    for name in ("leaf-01", "leaf-02"):
        world.inventory.store(name, OTHER_ADMIN)
    plan = await world.plan_of_both()
    assert (plan["devices"], plan["refused"]) == (2, 2)
    done = (await world.confirm_all(plan)).json()
    assert done["new_template"]["result"] == "created" and not world.inventory.writes
    assert outcomes(done) == [("not_tried", row["refused"]) for row in plan["rows"]]
    assert list(read_steps((await _stored(plan)).steps)) == [TEMPLATE]


async def test_a_name_taken_after_the_review_is_refused_and_keeps_its_owner(world):
    """The template's: nothing of the plan is written. A device's: that row alone is refused."""
    theirs = world.inventory.store_template({"name": NAME, "sections": []}, OTHER_ADMIN)
    world.inventory.templates.clear()
    plans = [await world.plan_of_both(), await world.plan_of_both()]
    world.inventory.templates[NAME] = dict(theirs)
    done = (await world.confirm_all(plans[0])).json()
    assert (done["new_template"]["result"], done["new_template"]["reason"]) == ("refused", TAKEN)
    assert done["outcomes"] == {"not_tried": 2} and not world.inventory.writes
    assert world.inventory.templates == {NAME: theirs}

    world.inventory.templates.clear()
    world.inventory.store("leaf-02", OTHER_ADMIN)
    before = dict(world.inventory.devices["leaf-02"])
    done = (await world.confirm_all(plans[1])).json()
    taken = ("refused", "Device with name 'leaf-02' already exists")
    assert outcomes(done) == [CREATED, taken]
    assert world.inventory.devices["leaf-02"] == before


def _touched(world, **changes):
    """Somebody else writes the new template, as inventory stores it."""
    written = {"modified_by": str(OTHER_ADMIN), "updated_at": "2027-01-01T00:00:00Z"}
    world.inventory.templates[NAME] |= {**written, **changes}


def _renamed(world):
    _touched(world, name="Renamed")
    world.inventory.templates["Renamed"] = world.inventory.templates.pop(NAME)


def _relabeled(world):
    sections = json.loads(json.dumps(world.inventory.templates[NAME]["sections"]))
    sections[0]["fields"][0]["label"] = "Another label"
    _touched(world, sections=sections)


def _replaced(world):
    _renamed(world)
    world.inventory.store_template(world.inventory.template_writes[-1][0], OTHER_ADMIN)


CHANGED = ("refused", CHANGED_SINCE.format(name=NAME))
GONE = ("refused", GONE_SINCE.format(name=NAME))
MEANWHILE = {
    "nothing": (lambda world: None, CREATED),
    "deleted": (lambda world: world.inventory.templates.clear(), GONE),
    "renamed": (_renamed, CHANGED),
    "another of its name": (_replaced, CHANGED),
    "a label changed": (_relabeled, CHANGED),
    "its icon changed": (lambda world: _touched(world, icon="x"), CHANGED),
}


@pytest.mark.parametrize("meanwhile, end", MEANWHILE.values(), ids=MEANWHILE)
async def test_a_template_changed_before_the_devices_are_written_gets_none(world, meanwhile, end):
    """Between the read-back and the import: each row says why, and the plan that the template
    was touched. What is left is planned again on the template as it is, if it is there."""
    plan = await world.plan_of_both()
    world.inventory.before_import = lambda: meanwhile(world)
    done = (await world.confirm_all(plan)).json()
    assert done["state"] == "done" and outcomes(done) == [end, end]
    assert done["problem"] == (None if end == CREATED else TEMPLATE_CHANGED_MEANWHILE_TEXT)
    assert len(world.inventory.devices) == (2 if end == CREATED else 0)
    assert len(world.inventory.writes) == len(world.inventory.template_writes) == 1
    world.inventory.before_import = None
    again = await world.again(plan)
    if end != CHANGED:
        code = "nothing_left" if end == CREATED else "template_gone"
        assert _refusal(again) == (409, code)
    else:
        stored = world.inventory.templates
        [its] = [t for t in stored.values() if t["id"] == done["new_template"]["template_id"]]
        assert again.status_code == 201 and again.json()["template_name"] == its["name"]
        left = (await world.confirm_all(again.json())).json()
        assert outcomes(left) == [CREATED, CREATED]
        assert world.inventory.writes[-1].template == (its["id"], its["updated_at"])


@pytest.mark.parametrize("is_lost", [False, True])
@pytest.mark.parametrize("meanwhile, end", MEANWHILE.values(), ids=MEANWHILE)
async def test_a_template_changed_after_its_last_device_is_told(world, meanwhile, end, is_lost):
    """No row was refused, so nothing else of the plan would say it. The devices are on it."""
    plan = await world.plan_of_both()

    def import_it(_sent, honest):
        meanwhile(world)
        return httpx.ReadTimeout("x") if is_lost else honest

    world.inventory.on_import = import_it
    done = (await world.confirm_all(plan)).json()
    assert done["state"] == "done" and done["outcomes"] == {"created": 2}
    assert done["problem"] == (None if end == CREATED else TEMPLATE_CHANGED_MEANWHILE_TEXT)
    assert (await world.get(plan)).json() == done
    assert len(world.inventory.writes) == len(world.inventory.template_writes) == 1


async def test_the_devices_name_the_template_as_it_was_read_back(world):
    """Its id and its version, from the one answer that was compared with the plan. The
    rehearsals name none: the template is not stored yet."""
    plan = await world.plan_of_both()
    assert (await world.confirm_all(plan)).json()["outcomes"] == {"created": 2}
    its = world.inventory.templates[NAME]
    assert [sent.template for sent in world.inventory.imports] == [(its["id"], its["updated_at"])]


async def test_a_template_read_back_without_a_version_gets_no_device(world):
    plan = await world.plan_of_both()

    def without(_request, honest):
        items = [{k: v for k, v in t.items() if k != "updated_at"} for t in honest.json()["items"]]
        return httpx.Response(200, json={"items": items})

    world.inventory.on_templates = without
    done = (await world.confirm_all(plan)).json()
    assert done["new_template"]["reason"] == TEMPLATE_UNREAD_TEXT
    assert outcomes(done) == [("not_tried", TEMPLATE_NOT_AS_REVIEWED_TEXT)] * 2
    assert not world.inventory.writes


async def test_a_template_that_cannot_be_read_after_the_devices_says_nothing(world, monkeypatch):
    plan = await world.plan_of_both()

    async def not_read(*_):
        raise inventory.not_read("template", httpx.ConnectError("x"))

    monkeypatch.setattr(inventory, "read_template", not_read)
    done = (await world.confirm_all(plan)).json()
    assert (done["problem"], done["outcomes"]) == (None, {"created": 2})


async def test_a_plan_altered_in_the_store_is_not_written(world):
    plan = await world.plan_of_both()
    kept = await _stored(plan)
    rows = [{**kept.rows[0], "name": "other"}, kept.rows[1]]
    for change in ({"rows": rows}, {"new_template": {**kept.new_template, "vendor": "x"}}):
        async with AsyncSessionLocal() as db:
            where = DevicePlan.id == uuid.UUID(plan["id"])
            await db.execute(update(DevicePlan).where(where).values(**change))
            await db.commit()
        assert _refusal(await world.confirm_all(plan)) == (409, "another_plan")
        async with AsyncSessionLocal() as db:
            as_before = {"rows": kept.rows, "new_template": kept.new_template}
            await db.execute(update(DevicePlan).where(where).values(**as_before))
            await db.commit()
    assert not world.inventory.template_writes


async def test_each_step_is_on_record_when_its_request_arrives(world):
    """And the devices' one holds the id of the template they go on."""
    plan, seen = await world.plan_of_both(), []

    async def look(_sent, honest):
        stored = await _stored(plan)
        steps = read_steps(stored.steps)
        ids = [dict(step.end.ids) if step.end else None for step in steps.values()]
        times = [(step.runs_until - step.sent_at).total_seconds() for step in steps.values()]
        seen.append((stored.state, stored.confirmed_by, list(steps), ids, times, stored.results))
        return honest

    world.inventory.on_template_import = world.inventory.on_import = look
    assert (await world.confirm_all(plan)).status_code == 200
    made = {"template": world.inventory.templates[NAME]["id"]}
    assert seen == [
        ("confirmed", ADMIN, [TEMPLATE], [None], [TEMPLATE_STEP], None),
        ("confirmed", ADMIN, [TEMPLATE, DEVICES], [made, None], [TEMPLATE_STEP, STEP], {}),
    ]


# The plan of two devices on a planned template, and its fingerprint as this service first made
# it. Never compute the second one here.
PLANNED_FINGERPRINT = "b13421bd248e7ca8e4b59dea9fb95d53fc9f6d05f4e5d19457b80cb46e7afdf3"


def test_the_fingerprint_of_a_plan_of_both_is_a_fixed_value():
    template = {
        **{"name": "T", "template_type": "device", "driver_id": DRIVER_ID, "driver_name": "d"},
        **{"exclusive": True, "description": None, "vendor": "v", "model": "m"},
        **{"part_number": None, "sections": [{"name": "A", "fields": []}]},
    }
    marks = {"name": [], "values": {}, "from_template": [], "missing": []}
    row = {"number": 1, "name": "a", "values": {}, "waits_for": [], "marks": marks}
    content = PlanContent(
        template_id=None,
        template_name="T",
        template_updated_at=None,
        topology_type="PHYSICAL",
        fields=[],
        rows=[{**row, "refused": None}],
        masked_lines=[],
        from_plan_id=TEMPLATE_ID,
        new_template=template,
    )
    assert fingerprint(content) == PLANNED_FINGERPRINT


# --- What became of both ----------------------------------------------------------------------


def _ends_with(end):
    return lambda _sent, _honest: end


def _report(*rows):
    def answer(_sent, _honest):
        made = [
            {"row": n, "identity": f"leaf-0{n + 1}", "action": action, "reason": reason}
            for n, (action, reason) in enumerate(rows)
        ]
        return httpx.Response(200, json={"dry_run": False, "rows": made})

    return answer


NO = ("reject", "a judgment")
REFUSED = ("refused", "a judgment")
LOST = ("not_known", LOST_ANSWER_TEXT)
# Of the devices' import: how it is answered, which devices inventory holds then, and what is said
# of each of the two.
DEVICE_ENDS = {
    "created": (None, 2, [CREATED, CREATED]),
    "one refused": (_report(YES, NO), 1, [CREATED, REFUSED]),
    "both refused": (_report(NO, NO), 0, [REFUSED, REFUSED]),
    "busy, stored all the same": (_report(BUSY, YES), 2, [CREATED, CREATED]),
    "busy, and none stored": (
        _report(BUSY, BUSY),
        0,
        [("refused", DATABASE_UNAVAILABLE_REASON)] * 2,
    ),
    "lost, both stored": (_ends_with(httpx.ReadTimeout("x")), 2, [CREATED, CREATED]),
    "lost, one stored": (_ends_with(httpx.Response(500)), 1, [CREATED, LOST]),
    "lost, none stored": (_ends_with(httpx.ReadTimeout("x")), 0, [LOST, LOST]),
    "not sent": (_ends_with(httpx.ConnectError("x")), 0, [("not_tried", NOT_SENT_TEXT)] * 2),
    "signed out": (
        _ends_with(httpx.Response(401, json={"detail": "Expired"})),
        0,
        [("not_tried", "The inventory refused the request: Expired")] * 2,
    ),
    "changed instead of created": (
        _report(("update", None), YES),
        2,
        [("changed_existing", CHANGED_EXISTING_TEXT), CREATED],
    ),
}


@pytest.mark.parametrize("answer, kept, said", DEVICE_ENDS.values(), ids=DEVICE_ENDS)
async def test_each_end_of_the_devices_is_told_beside_a_created_template(
    world, request, answer, kept, said
):
    plan = await world.plan_of_both()

    def import_them(sent, honest):
        for name in list(world.inventory.devices)[kept:]:
            del world.inventory.devices[name]
        return answer(sent, honest) if answer else honest

    world.inventory.on_import = import_them
    done = (await world.confirm_all(plan)).json()
    assert outcomes(done) == said and done["finished_at"]
    made = done["new_template"]
    assert (made["result"], made["reason"]) == CREATED
    assert made["template_id"] == world.inventory.templates[NAME]["id"]
    assert ("leaf-01" in (done["problem"] or "")) == (said[0][0] == "changed_existing")
    for resp in (await world.get(plan), await world.confirm_all(plan)):
        assert resp.json() == done
    assert (len(world.inventory.template_writes), len(world.inventory.writes)) == (1, 1)
    # Where they were looked for, it was on the template this confirm created.
    lists = [r.url.params for r in world.inventory.requests if r.url.path == "/devices"]
    asked = [params for params in lists if "template_id" in params]
    assert all(params["template_id"] == made["template_id"] for params in asked)
    is_read_again = any(word in request.node.callspec.id for word in ("lost", "busy"))
    assert bool(asked) == is_read_again


async def test_a_lost_answer_is_looked_for_on_the_template_of_the_plan(world):
    """In one list of its devices, and not under names of devices that came before they were
    sent, the person's own among them."""
    plan = await world.plan_of_both()

    def lose(_sent, _honest):
        return httpx.ReadTimeout("x")

    def by_hand(_row, honest):
        # Made by the person while the template was written, after the plan was confirmed.
        at = datetime.now(UTC) - timedelta(seconds=1)
        world.inventory.store("leaf-02", ADMIN, at=at, template_id=TEMPLATE_ID)
        return honest

    mark = store.mark_step

    async def a_second_later(db, plan_id, *args, **kwargs):
        # The steps are told apart by the second, the grain of this database's clock.
        await let_time_pass(AsyncSessionLocal, plan, 5)
        return await mark(db, plan_id, *args, **kwargs)

    world.inventory.on_template_import, world.inventory.on_import = by_hand, lose
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(store, "mark_step", a_second_later)
        done = (await world.confirm_all(plan)).json()
    assert outcomes(done) == [
        CREATED,
        ("refused", "Device with name 'leaf-02' already exists"),
    ]
    lists = [r.url.params for r in world.inventory.requests if r.url.path == "/devices"]
    made = world.inventory.templates[NAME]["id"]
    assert [p.get("template_id") or p.get("search") for p in lists] == [made, "leaf-02"]


# --- A confirm that stopped -------------------------------------------------------------------


class Stopped(RuntimeError):
    """The process that served the confirm is gone."""


async def _gone(*_args, **_kwargs):
    raise Stopped


def _on_call(target, name, number):
    """`target.name` as it is, but that its call `number` never comes back."""

    def stop(patch, _world):
        real, calls = getattr(target, name), []

        async def once(*args, **kwargs):
            calls.append(name)
            if len(calls) == number:
                raise Stopped
            return await real(*args, **kwargs)

        patch.setattr(target, name, once)

    return stop


def _while_out(hook):
    def stop(_patch, world):
        def answer(*_):
            raise Stopped

        setattr(world.inventory, hook, answer)

    return stop


SAID_LOST = [CREATED, CREATED]
NOT_REACHED = [("not_tried", NOT_REACHED_TEXT)] * 2
# Where the process stops; how many of the two requests inventory got; the last step on record;
# and once its time is over, what is said of the template and of the two devices.
STOPS = {
    "before the first mark": (_on_call(store, "mark_confirmed", 1), (0, 0), None, None, None),
    "before the template is sent": (
        _on_call(inventory, "send_template_import", 1),
        (0, 0),
        TEMPLATE,
        "not_known",
        NOT_REACHED,
    ),
    "while the template is out": (
        _while_out("on_template_import"),
        (1, 0),
        TEMPLATE,
        "created",
        NOT_REACHED,
    ),
    "before the template's end is stored": (
        _on_call(store, "store_results", 1),
        (1, 0),
        TEMPLATE,
        "created",
        NOT_REACHED,
    ),
    "before the template is read back": (
        _on_call(flow, "_look_for_template", 1),
        (1, 0),
        TEMPLATE,
        "created",
        NOT_REACHED,
    ),
    "before its id is stored": (
        _on_call(store, "store_results", 2),
        (1, 0),
        TEMPLATE,
        "created",
        NOT_REACHED,
    ),
    "before the second mark": (
        _on_call(store, "mark_step", 1),
        (1, 0),
        TEMPLATE,
        "created",
        NOT_REACHED,
    ),
    "before the devices are sent": (
        _on_call(inventory, "send_import", 1),
        (1, 0),
        DEVICES,
        "created",
        [LOST] * 2,
    ),
    "while the devices are out": (_while_out("on_import"), (1, 1), DEVICES, "created", SAID_LOST),
    "before the devices' end is stored": (
        _on_call(store, "store_results", 3),
        (1, 1),
        DEVICES,
        "created",
        SAID_LOST,
    ),
}


@pytest.mark.parametrize("first", ["the list", "a reader", "a second confirm"])
@pytest.mark.parametrize("how, sent, last, template, rows", STOPS.values(), ids=STOPS)
async def test_a_confirm_of_both_that_stopped_says_what_inventory_holds(
    world, how, sent, last, template, rows, first
):
    plan = await world.plan_of_both()
    with pytest.MonkeyPatch.context() as patch, pytest.raises(Stopped):
        how(patch, world)
        await world.confirm_all(plan)
    world.inventory.on_template_import = world.inventory.on_import = None

    def requests():
        return len(world.inventory.template_writes), len(world.inventory.writes)

    assert requests() == sent
    if last is None:
        assert (await world.get(plan)).json() == plan
        assert outcomes((await world.confirm_all(plan)).json()) == [CREATED] * 2
        return
    assert list(read_steps((await _stored(plan)).steps))[-1] == last

    async def read(who) -> dict:
        if who == "the list":
            listed = (await world.client.get("/admin/plans", headers=headers())).json()["items"]
            return next(item for item in listed if item["id"] == plan["id"])
        resp = await (world.confirm_all(plan) if who == "a second confirm" else world.get(plan))
        assert resp.status_code == 200, resp.text
        return resp.json()

    # Inside the time of every step on record, here the template's, nobody says more than that it
    # is being written. The margin is wider than a second, the grain of this database's clock.
    await let_time_pass(AsyncSessionLocal, plan, TEMPLATE_STEP - 20)
    for who in ("the list", "a reader", "a second confirm"):
        assert (await read(who))["state"] == "confirmed"
    await let_time_pass(AsyncSessionLocal, plan, 25)
    if first == "the list":
        listed = await read("the list")
        counted = {"not_known": 2} if last == DEVICES else {"not_tried": 2}
        assert (listed["state"], listed["outcomes"]) == ("done", counted)
    said = await read("a reader" if first == "the list" else first)
    assert (said["new_template"]["result"], outcomes(said)) == (template, rows)
    holds = world.inventory.templates.get(NAME, {}).get("id")
    assert said["new_template"]["template_id"] == holds and said["finished_at"]
    assert (holds is not None) == (template == "created")
    for who in ("a reader", "a second confirm"):
        assert await read(who) == said
    assert requests() == sent


async def test_readers_during_a_confirm_see_it_written_and_change_nothing(world):
    """At each point between its steps, and it still ends as one nobody looked at."""
    plan, states = await world.plan_of_both(), []

    async def look(*_args):
        resp = await world.get(plan, OTHER_ADMIN)
        listed = (await world.client.get("/admin/plans", headers=headers())).json()["items"]
        states.extend([resp.json()["state"], listed[0]["state"] if listed else None])
        assert outcomes(resp.json()) == [(None, None)] * 2
        return _args[1] if len(_args) == 2 else None

    def watched(name):
        real = getattr(store, name)

        async def call(*args, **kwargs):
            if name != "store_results" or kwargs.get("steps_follow"):
                await look()
            done = await real(*args, **kwargs)
            if name != "store_results" or kwargs.get("steps_follow"):
                await look()
            return done

        return call

    world.inventory.on_template_import = world.inventory.on_import = look
    with pytest.MonkeyPatch.context() as patch:
        for name in ("store_results", "mark_step"):
            patch.setattr(store, name, watched(name))
        done = (await world.confirm_all(plan)).json()
    assert outcomes(done) == [CREATED] * 2
    assert len(states) == 16 and states.count("confirmed") >= 8 and "done" not in states


@pytest.mark.parametrize("closer", ["the list", "a reader"])
async def test_devices_are_not_sent_once_a_reader_closed_the_plan(world, closer):
    """The template took all of its time. The mark of the devices' step is refused then, and
    they were not tried: a fact, and no reader is told otherwise later."""
    plan, mark, closed = await world.plan_of_both(), store.mark_step, []

    async def too_late(*args, **kwargs):
        await let_time_pass(AsyncSessionLocal, plan, TEMPLATE_STEP + 5)
        if closer == "the list":
            await world.client.get("/admin/plans", headers=headers())
        else:
            closed.append((await world.get(plan)).json())
        deadline = await mark(*args, **kwargs)
        assert deadline is None
        return deadline

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(store, "mark_step", too_late)
        done = (await world.confirm_all(plan)).json()
    assert outcomes(done) == NOT_REACHED and not world.inventory.writes
    assert done["new_template"]["result"] == "created" and done["finished_at"]
    assert done["state"] == "done" and closed in ([], [done])
    assert (await world.get(plan)).json() == done


async def test_a_slow_template_gives_the_devices_their_whole_time(world):
    """Nobody looked while its time ran out, so the plan goes on, with the time of the step."""
    plan, mark, deadlines = await world.plan_of_both(), store.mark_step, []

    async def late(*args, **kwargs):
        await let_time_pass(AsyncSessionLocal, plan, TEMPLATE_STEP + 5)
        began = asyncio.get_running_loop().time()
        deadlines.append(await mark(*args, **kwargs) - began)
        assert (await world.get(plan)).json()["state"] == "confirmed"
        return began + deadlines[0]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(store, "mark_step", late)
        done = (await world.confirm_all(plan)).json()
    assert outcomes(done) == [CREATED] * 2
    assert deadlines == [pytest.approx(STEP, abs=2)]


async def test_devices_held_up_past_their_time_are_not_sent(world, monkeypatch):
    plan, mark = await world.plan_of_both(), store.mark_step

    async def held_up(*args, **kwargs):
        return await mark(*args, **kwargs) - STEP - 1

    monkeypatch.setattr(store, "mark_step", held_up)
    done = (await world.confirm_all(plan)).json()
    assert outcomes(done) == [("not_tried", HELD_UP_TEXT)] * 2 and not world.inventory.writes
    assert done["new_template"]["result"] == "created"


async def test_a_browser_that_leaves_between_the_steps_leaves_a_true_record(world):
    plan, reached = await world.plan_of_both(), asyncio.Event()

    async def never(*_args, **_kwargs):
        reached.set()
        await asyncio.Event().wait()

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(store, "mark_step", never)
        confirm = asyncio.create_task(world.confirm_all(plan))
        await reached.wait()
        confirm.cancel()
        with pytest.raises(asyncio.CancelledError):
            await confirm
    await let_time_pass(AsyncSessionLocal, plan, TEMPLATE_STEP + 5)
    said = (await world.get(plan)).json()
    assert outcomes(said) == NOT_REACHED and said["new_template"]["result"] == "created"
    assert not world.inventory.writes


# --- Planning the rest again ------------------------------------------------------------------


def _clear(world):
    world.inventory.templates.clear()


def _change(**changes):
    def change(world):
        world.inventory.templates[NAME] |= changes

    return change


def _theirs(**changes):
    """Another person's template has the name by then."""

    def change(world):
        row = world.inventory.template_writes[-1][0]
        world.inventory.templates.clear()
        world.inventory.store_template({**row, **changes}, OTHER_ADMIN)

    return change


def _as_it_is(_world):
    pass


def _no(*_):
    row = {"row": 0, "identity": NAME, "action": "reject", "reason": "not now"}
    return httpx.Response(200, json={"dry_run": False, "rows": [row]})


OTHER_FIELDS = [{"name": "A", "fields": []}]
PLANNED, STORED = "on the planned template", "on the stored template"
# How the template's import was answered; what inventory holds of it when the confirm reads it
# back, and when the rest is planned; the word of the template; and what the rest stands on, or
# the code of its refusal.
AGAIN = {
    "created, the devices refused": (None, _as_it_is, _as_it_is, "created", STORED),
    "created, changed since": (
        None,
        _as_it_is,
        _change(description="new"),
        "created",
        STORED,
    ),
    "created, its address field gone": (
        None,
        _as_it_is,
        _change(sections=OTHER_FIELDS),
        "created",
        "template_changed",
    ),
    "created, its address field a password": (
        None,
        _as_it_is,
        _change(
            sections=[{"name": "A", "fields": [{"key": "ip", "label": "x", "type": "password"}]}]
        ),
        "created",
        "template_changed",
    ),
    "created, then renamed": (None, _as_it_is, _change(name="Renamed"), "created", STORED),
    "created, then deleted": (None, _as_it_is, _clear, "created", "template_gone"),
    "created, and not as reviewed": (
        None,
        _change(icon="x", modified_by=str(OTHER_ADMIN)),
        _as_it_is,
        "created",
        STORED,
    ),
    "created, and gone at once": (None, _clear, _as_it_is, "created", "template_gone"),
    "created, then another of the name": (
        None,
        _theirs(vendor="x"),
        _as_it_is,
        "created",
        "template_name_taken",
    ),
    "refused, none there": (_no, _clear, _as_it_is, "refused", PLANNED),
    "refused, an equal one there": (_no, _clear, _theirs(), "refused", STORED),
    "refused, another there": (
        _no,
        _clear,
        _theirs(vendor="x"),
        "refused",
        "template_name_taken",
    ),
    # Judged for what it is, and not for whether a device could be made on it.
    "refused, a dynamic one there": (
        _no,
        _clear,
        _theirs(template_type="dynamic"),
        "refused",
        "template_name_taken",
    ),
    "lost, none there": (
        lambda *_: httpx.ReadTimeout("x"),
        _clear,
        _as_it_is,
        "not_known",
        PLANNED,
    ),
    "lost, an equal one without a creator": (
        lambda *_: httpx.ReadTimeout("x"),
        _change(created_by=None),
        _as_it_is,
        "not_known",
        STORED,
    ),
    "lost, and there by the time of the next opening": (
        lambda *_: httpx.ReadTimeout("x"),
        _clear,
        lambda world: world.inventory.store_template(world.inventory.template_writes[0][0]),
        "not_known",
        STORED,
    ),
    "not sent": (lambda *_: httpx.ConnectError("x"), _clear, _as_it_is, "not_tried", PLANNED),
    "refused whole": (lambda *_: httpx.Response(403), _clear, _as_it_is, "not_tried", PLANNED),
}


@pytest.mark.parametrize("way", [_from_a_text, _from_a_table])
@pytest.mark.parametrize("answer, then, later, word, stands_on", AGAIN.values(), ids=AGAIN)
async def test_the_rest_is_planned_on_the_template_that_exists_now(
    world, way, answer, then, later, word, stands_on
):
    """And whatever it stands on, the template is never created a second time."""
    plan = (await way(world, await world.template_plan())).json()

    def import_it(row, honest):
        then(world)
        return answer(row, honest) if answer else honest

    world.inventory.on_template_import = import_it

    def refuse_whole(*_):
        world.inventory.devices.clear()
        return httpx.Response(403)

    world.inventory.on_import = refuse_whole
    done = (await world.confirm_all(plan)).json()
    assert done["new_template"]["result"] == word and done["outcomes"] == {"not_tried": 2}
    world.inventory.on_template_import = world.inventory.on_import = None
    later(world)
    kept, calls = await _count(), len(world.model.calls)
    resp = await world.again(done)
    assert len(world.model.calls) == calls
    if stands_on not in (PLANNED, STORED):
        assert _refusal(resp) == (409, stands_on) and await _count() == kept
        assert "Refine" not in resp.text
        return
    assert resp.status_code == 201, resp.text
    rest = resp.json()
    assert [(r["name"], r["values"], r.get("source")) for r in rest["rows"]] == [
        (r["name"], r["values"], r.get("source")) for r in plan["rows"]
    ]
    assert rest["from_plan_id"] == plan["id"]
    assert rest.get("source_table") == plan.get("source_table")
    stored = await _stored(rest)
    if stands_on == PLANNED:
        assert stored.new_template == (await _stored(plan)).new_template
        assert rest["new_template"]["result"] is None and stored.template_id is None
    else:
        [made] = world.inventory.templates.values()
        assert str(stored.template_id) == made["id"] and stored.new_template is None
        assert "new_template" not in rest and rest["template_name"] == made["name"]

    # The passwords were kept nowhere, so they are asked for again.
    assert _refusal(await world.confirm_all(rest, passwords={})) == (422, "password_missing")
    writes = len(world.inventory.template_writes)
    last = (await world.confirm_all(rest)).json()
    assert last["outcomes"] == {"created": 2}
    assert len(world.inventory.template_writes) == writes + (stands_on == PLANNED)
    assert len(world.inventory.templates) == 1


async def test_only_what_was_refused_or_not_tried_is_planned_again(world):
    plan = await world.plan_of_both()
    world.inventory.on_import = _report(YES, NO)
    done = (await world.confirm_all(plan)).json()
    world.inventory.on_import = None
    del world.inventory.devices["leaf-02"]
    rest = (await world.again(done)).json()
    assert [row["name"] for row in rest["rows"]] == ["leaf-02"]
    assert rest["devices"] == 1 and "creates_template" not in rest
    assert (await world.confirm(rest)).json()["outcomes"] == {"created": 1}
    last = await world.again((await world.get(rest)).json())
    assert _refusal(last) == (409, "nothing_left")


@pytest.mark.parametrize(
    "answer, status, code",
    [
        (httpx.Response(401, json={"detail": "Expired"}), 401, "inventory_refused"),
        (httpx.Response(403), 403, "inventory_refused"),
        (httpx.Response(500), 503, "inventory_unreachable"),
        (httpx.ConnectError("x"), 503, "inventory_unreachable"),
        (httpx.Response(200, json={"items": 1}), 503, "inventory_unreachable"),
    ],
)
async def test_a_name_that_cannot_be_read_plans_nothing_again(world, answer, status, code):
    """It is not known then whether there is a template to stand on."""
    plan = await world.plan_of_both()
    world.inventory.on_template_import = lambda *_: httpx.ConnectError("x")
    done = (await world.confirm_all(plan)).json()
    world.inventory.templates.clear()
    world.inventory.on_templates = lambda *_: answer
    kept = await _count()
    assert _refusal(await world.again(done)) == (status, code) and await _count() == kept


async def test_a_plan_of_both_is_not_planned_again_while_it_is_written(world):
    plan = await world.plan_of_both()
    assert _refusal(await world.again(plan)) == (409, "plan_not_finished")
    answers = []

    async def during(_sent, honest):
        answers.append(_refusal(await world.again(plan)))
        return honest

    world.inventory.on_template_import = world.inventory.on_import = during
    done = (await world.confirm_all(plan)).json()
    assert answers == [(409, "plan_not_finished")] * 2
    assert _refusal(await world.again(done)) == (409, "nothing_left")
