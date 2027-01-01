"""A plan that creates a new template, through the real app (ADR 0020, issue #2622): what is
planned, rehearsed, and written is what the person sent; the rehearsal's answers; a confirm
only for what was shown; each end of the confirm, stopped ones too, told truly; and what the
routes that were there before say of such a plan.

Inventory is the stand-in of `_plan_world.py`. The functions themselves are in
`test_device_plan_template.py`, and what needs PostgreSQL in `test_device_plans_live_pg.py`.
"""

import asyncio
import json
import time
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx
from app import config as config_module
from app.database import AsyncSessionLocal, Base, engine
from app.main import app
from app.models.ai_usage import AIUsage
from app.models.device_plan import DevicePlan
from app.schemas.device_plan_template import READ_BY_EVERYONE_TEXT
from app.services import device_plan_flow as flow
from app.services import device_plan_inventory as inventory
from app.services import device_plan_store as store
from app.services.device_plan import fingerprint
from app.services.device_plan_results import (
    DATABASE_UNAVAILABLE_REASON,
    HELD_UP_TEXT,
    NOT_REACHED_TEXT,
    NOT_SENT_TEXT,
)
from app.services.device_plan_steps import TEMPLATE, read_steps
from app.services.device_plan_template_ends import (
    CHANGED_EXISTING_TEMPLATE_TEXT,
    LOST_TEMPLATE_TEXT,
    NO_TEMPLATE_TEXT,
    TEMPLATE_CHANGED_TEXT,
    TEMPLATE_DATABASE_FAILED_TEXT,
    TEMPLATE_DIFFERS_TEXT,
    TEMPLATE_GONE_TEXT,
    TEMPLATE_NOT_AS_REVIEWED_TEXT,
    TEMPLATE_NOT_KNOWN_TEXT,
    TEMPLATE_UNREAD_TEXT,
    TEMPLATE_UNSURE_TEXT,
)
from sqlalchemy import func, select, update

from tests._plan_world import (
    ADMIN,
    DRIVER_ID,
    ONE_TEMPLATE,
    OTHER_ADMIN,
    TEMPLATE_ID,
    driver,
    given_field,
    given_template,
    headers,
    let_time_pass,
    make_world,
)

HIDDEN = "never-show-7c1d"
NAME = given_template()["name"]
TAKEN = f"Template with name '{NAME}' already exists"
# Past the time of the template's step: its import's, and that of the read after it.
PAST_THE_STEP = inventory.IMPORT_TIMEOUT_SECONDS + flow.SETTLE_DEADLINE_SECONDS + 5
INSIDE_THE_STEP = PAST_THE_STEP - 15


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


async def _count(model=DevicePlan) -> int:
    async with AsyncSessionLocal() as db:
        return (await db.execute(select(func.count()).select_from(model))).scalar()


async def _stored(plan) -> DevicePlan:
    async with AsyncSessionLocal() as db:
        query = select(DevicePlan).where(DevicePlan.id == uuid.UUID(plan["id"]))
        return (await db.execute(query)).scalar_one()


async def _listed(world, plan, person=ADMIN) -> dict:
    resp = await world.client.get("/admin/plans", headers=headers(person=person))
    assert resp.status_code == 200, resp.text
    [found] = [item for item in resp.json()["items"] if item["id"] == plan["id"]]
    return found


def _end(plan: dict) -> tuple:
    made = plan["new_template"]
    return plan["state"], made["result"], made["reason"]


# --- Planning it ------------------------------------------------------------------------------


async def test_what_is_planned_rehearsed_and_written_is_what_the_person_sent(world, monkeypatch):
    """Without a provider, without tokens, and with the caller's own sign-in on every request."""
    monkeypatch.setattr(config_module.settings, "ai_api_key", "")
    monkeypatch.setattr(config_module.settings, "ai_base_url", "")
    given = given_template(description="Spine", part_number="DCS-7280SR3", exclusive=False)
    resp = await world.client.post("/admin/plans/template", json=given, headers=headers())
    assert resp.status_code == 201, resp.text
    plan = resp.json()
    assert not world.model.calls and await _count(AIUsage) == 0
    assert (plan["state"], plan["creates_template"], plan["topology_type"]) == ("open", True, None)
    assert (plan["devices"], plan["rows"], plan["explanation"]) == (0, [], "")

    stored = (await _stored(plan)).new_template
    fields = [
        {
            "key": field["key"],
            "label": field["label"],
            "type": field["type"],
            "required": field.get("required", False),
            "default": field.get("default"),
            "options": field.get("options"),
        }
        for field in given["sections"][0]["fields"]
    ]
    row = {
        **{key: given[key] for key in ("name", "vendor", "model", "part_number", "description")},
        "exclusive": False,
        "template_type": "device",
        "driver_name": "eos-ssh",
        "sections": [{"name": "Login", "fields": fields}],
    }
    assert stored == {**row, "driver_id": DRIVER_ID}
    assert world.inventory.template_bodies == [
        ("/import/rehearsal", {"templates": [row], "devices": []})
    ]
    assert not world.inventory.templates
    shown = plan["new_template"]
    assert (shown["result"], shown["reason"], shown["template_id"]) == (None, None, None)
    assert {key: shown[key] for key in stored if key not in ("template_type", "sections")} == {
        key: stored[key] for key in stored if key not in ("template_type", "sections")
    }
    assert [
        {k: v for k, v in field.items() if k != "warning"}
        for field in shown["sections"][0]["fields"]
    ] == fields

    done = (await world.confirm_template(plan)).json()
    assert world.inventory.template_writes == [[row]]
    assert _end(done) == ("done", "created", None)
    made = world.inventory.templates[NAME]
    assert done["new_template"]["template_id"] == made["id"] and done["finished_at"]
    assert (await _stored(plan)).new_template == stored
    # Opened again it says the same and asks nothing more.
    asked = len(world.inventory.requests)
    assert (await world.get(plan)).json() == done == (await world.confirm_template(plan)).json()
    assert len(world.inventory.requests) == asked
    sent = {request.headers["authorization"] for request in world.inventory.requests}
    assert all(name.startswith("Bearer ") for name in sent)
    assert not any("x-internal-token" in request.headers for request in world.inventory.requests)
    # The one GET of the driver before the rehearsal, and one before the write.
    paths = [request.url.path for request in world.inventory.requests]
    driver_read = f"/drivers/{DRIVER_ID}"
    assert paths == [driver_read, "/import/rehearsal", driver_read, "/templates/import"] + [
        "/templates"
    ]


@pytest.mark.parametrize(
    "fields, status, code",
    [
        ([given_field("k", secret=None)], 422, "field_not_answered"),
        ([given_field("k", "password", default=HIDDEN)], 422, "password_field_has_a_value"),
        ([given_field("k", "dropdown", secret=True, options=[HIDDEN])], 422, None),
        ([given_field("k", "password", secret=False, default=HIDDEN)], 422, "field_answers_differ"),
        # Not the shape of a field: the value stays out of that answer too.
        ([given_field("k", "password", default=[HIDDEN])], 422, "shape"),
    ],
)
async def test_a_template_without_an_honest_answer_goes_nowhere(
    world, caplog, capfd, fields, status, code
):
    resp = await world.plan_template(sections=[{"name": "A", "fields": fields}])
    if code == "shape":
        assert resp.status_code == status
    else:
        assert _refusal(resp) == (status, code or "password_field_has_a_value")
    assert not world.inventory.requests and await _count() == 0
    out, err = capfd.readouterr()
    assert HIDDEN not in resp.text + caplog.text + out + err


@pytest.mark.parametrize("kind", ["dynamic", "port"])
async def test_a_dynamic_or_a_port_template_is_refused_in_its_own_sentence(world, kind):
    resp = await world.plan_template(template_type=kind)
    [error] = resp.json()["detail"]
    assert resp.status_code == 422 and "Only a device template can be planned" in error["msg"]
    assert not world.inventory.requests


@pytest.mark.parametrize(
    "answer, status, code",
    [
        (None, 404, "driver_not_found"),
        (driver(connection_type="Hypervisor"), 422, "driver_not_usable"),
        (httpx.Response(401, json={"detail": "Expired"}), 401, "inventory_refused"),
        (httpx.Response(403, json={"detail": "No"}), 403, "inventory_refused"),
        (httpx.Response(500), 503, "inventory_unreachable"),
        (httpx.Response(200, json={"name": "eos-ssh"}), 503, "inventory_unreachable"),
        (httpx.Response(200, text="x"), 503, "inventory_unreachable"),
        (httpx.ConnectError("x"), 503, "inventory_unreachable"),
    ],
)
async def test_a_driver_that_cannot_be_used_or_read_makes_no_plan(world, answer, status, code):
    world.inventory.drivers[DRIVER_ID] = answer
    assert _refusal(await world.plan_template()) == (status, code)
    assert not world.inventory.template_bodies and await _count() == 0


def _rehearsed(action="create", reason=None, devices=None, **row):
    report = {"row": 0, "identity": NAME, "action": action, "reason": reason, **row}
    return httpx.Response(
        200,
        json={
            "templates": {"dry_run": True, "rows": [report]},
            "devices": devices or {"dry_run": True, "rows": []},
        },
    )


# Everything inventory's rehearsal can answer for one template, and everything else.
REHEARSALS = {
    "create": (_rehearsed(), None),
    "a judgment": (_rehearsed("reject", TAKEN), "template_refused"),
    "a judgment of no name": (_rehearsed("reject", "no name", identity=None), "template_refused"),
    "busy": (_rehearsed("reject", DATABASE_UNAVAILABLE_REASON), "list_not_checked"),
    "the database": (
        _rehearsed("reject", "the database refused the row: a value is longer"),
        "list_not_checked",
    ),
    "unexpected": (_rehearsed("reject", "the row could not be imported"), "list_not_checked"),
    "update": (_rehearsed("update"), "create_only_not_honored"),
    "skip": (_rehearsed("skip"), "create_only_not_honored"),
    "no reason": (_rehearsed("reject"), "list_not_checked"),
    "another action": (_rehearsed("created"), "list_not_checked"),
    "another name": (_rehearsed(identity="other"), "list_not_checked"),
    "a device": (
        _rehearsed(devices={"dry_run": True, "rows": [{"row": 0, "action": "create"}]}),
        "list_not_checked",
    ),
    "devices not dry": (_rehearsed(devices={"dry_run": False, "rows": []}), "list_not_checked"),
    "one report": (httpx.Response(200, json={"dry_run": True, "rows": []}), "list_not_checked"),
    "no JSON": (httpx.Response(200, text="x"), "list_not_checked"),
    "its turn did not come": (httpx.Response(409, json={"detail": "busy"}), "list_not_checked"),
    "signed out": (httpx.Response(401), "list_not_checked"),
    "not an admin": (httpx.Response(403), "list_not_checked"),
    "too large": (httpx.Response(413), "list_not_checked"),
    "unreadable": (httpx.Response(422, json={"detail": "no JSON"}), "list_not_checked"),
    "broken": (httpx.Response(500), "list_not_checked"),
    "slow": (httpx.ReadTimeout("x"), "list_not_checked"),
    "not there": (httpx.ConnectError("x"), "list_not_checked"),
}


@pytest.mark.parametrize("answer, code", REHEARSALS.values(), ids=REHEARSALS)
async def test_only_a_template_the_rehearsal_would_create_makes_a_plan(world, answer, code):
    world.inventory.on_template_rehearsal = lambda *_: answer
    resp = await world.plan_template()
    if code is None:
        assert resp.status_code == 201 and await _count() == 1
        return
    status = 422 if code == "template_refused" else 502
    assert _refusal(resp) == (status, code) and await _count() == 0
    message = resp.json()["detail"]["message"]
    assert "o plan was made" in message
    if code == "template_refused":
        reason = answer.json()["templates"]["rows"][0]["reason"]
        assert message.endswith(f": {reason}")
    assert not world.inventory.template_writes


async def test_a_reason_of_the_rehearsal_is_never_longer_than_its_limit(world):
    """Inventory names every faulty field in one reason."""
    world.inventory.on_template_rehearsal = lambda *_: _rehearsed("reject", "x" * 5000)
    message = (await world.plan_template()).json()["detail"]["message"]
    assert message.count("x") <= 1000


async def test_a_plain_field_named_like_a_credential_is_planned_with_a_warning(world):
    """Beside the answer "no" alone: a yes or no was not asked, and a password is hidden."""
    fields = [
        given_field("snmp_community"),
        {**given_field("a", "number"), "label": "Login PIN password"},
        given_field("rack"),
        given_field("has_password", "boolean"),
        given_field("password", "password"),
    ]
    plan = await world.template_plan(sections=[{"name": "A", "fields": fields}])
    warnings = [f["warning"] for f in plan["new_template"]["sections"][0]["fields"]]
    assert warnings == [READ_BY_EVERYONE_TEXT, READ_BY_EVERYONE_TEXT, None, None, None]


# --- A confirm writes only what was shown ---------------------------------------------------

WRONG_COUNTS = [
    None,
    *({**ONE_TEMPLATE, part: count} for part, count in (("template", 0), ("devices", 1))),
    *({**ONE_TEMPLATE, part: count} for part, count in (("groups", 1), ("template", 2))),
]


@pytest.mark.parametrize("writes", WRONG_COUNTS)
async def test_a_confirm_that_does_not_name_the_template_writes_nothing(world, writes):
    plan = await world.template_plan()
    asked = len(world.inventory.requests)
    for state in ("open", "done"):
        for body in ({"writes": writes}, {} if writes is None else {"writes": writes}):
            resp = await world.confirm(plan, passwords={}, **body)
            assert _refusal(resp) == (409, "not_all_shown")
            assert "1 new template" in resp.json()["detail"]["message"]
        assert len(world.inventory.requests) == asked
        assert (await _stored(plan)).state == state
        # It can still be confirmed by a page that shows it, and once only.
        if state == "open":
            assert (await world.confirm_template(plan)).status_code == 200
            asked = len(world.inventory.requests)


@pytest.mark.parametrize(
    "writes",
    [{}, {"template": 1}, {**ONE_TEMPLATE, "template": True}, {**ONE_TEMPLATE, "template": "1"}]
    + [{**ONE_TEMPLATE, "devices": -1}, 1],
)
async def test_counts_that_are_no_counts_are_refused(world, writes):
    plan = await world.template_plan()
    assert (await world.confirm(plan, passwords={}, writes=writes)).status_code == 422
    assert not world.inventory.template_writes and (await _stored(plan)).state == "open"


@pytest.mark.parametrize(
    "writes, is_taken",
    [
        ("absent", True),
        (None, True),
        ({"template": 0, "devices": 2, "groups": 0}, True),
        ({"template": 0, "devices": 1, "groups": 0}, False),
        ({"template": 1, "devices": 2, "groups": 0}, False),
        ({"template": 0, "devices": 2, "groups": 1}, False),
    ],
)
async def test_a_plan_of_devices_alone_needs_no_counts(world, writes, is_taken):
    plan = await world.plan()
    assert "creates_template" not in plan and "new_template" not in plan
    resp = await world.confirm(plan, **({} if writes == "absent" else {"writes": writes}))
    if is_taken:
        assert resp.status_code == 200 and resp.json()["outcomes"] == {"created": 2}
    else:
        assert _refusal(resp) == (409, "not_all_shown")
        assert "2 devices," in resp.json()["detail"]["message"] and not world.inventory.writes


@pytest.mark.parametrize(
    "now, code",
    [
        (None, "driver_changed"),
        (driver(name="eos-ssh "), "driver_changed"),
        (driver(name="EOS-SSH"), "driver_changed"),
        (httpx.Response(500), "inventory_unreachable"),
        (driver(description="new words"), None),
    ],
)
async def test_the_driver_is_read_again_before_the_write(world, now, code):
    plan = await world.template_plan()
    world.inventory.drivers[DRIVER_ID] = now
    resp = await world.confirm_template(plan)
    if code is None:
        assert resp.status_code == 200 and world.inventory.template_writes
        return
    assert _refusal(resp) == (409 if code == "driver_changed" else 503, code)
    assert not world.inventory.template_writes and (await _stored(plan)).state == "open"


@pytest.mark.parametrize(
    "change", [("name", "x"), ("driver_id", TEMPLATE_ID), ("exclusive", False), ("sections", [])]
)
async def test_a_template_altered_in_the_store_is_another_plan(world, change):
    plan = await world.template_plan()
    stored = (await _stored(plan)).new_template
    async with AsyncSessionLocal() as db:
        await db.execute(update(DevicePlan).values(new_template={**stored, change[0]: change[1]}))
        await db.commit()
    assert _refusal(await world.confirm_template(plan)) == (409, "another_plan")
    assert not world.inventory.template_writes


async def test_a_password_sent_for_a_template_is_not_asked_for(world):
    plan = await world.template_plan()
    for typed in ({"passwords": {"password": HIDDEN}}, {"row_passwords": {"1": {}}}):
        resp = await world.confirm_template(plan, **typed)
        assert _refusal(resp) == (422, "unknown_password_field") and HIDDEN not in resp.text
    assert not world.inventory.template_writes


# --- What became of it ---------------------------------------------------------------------


def _lost(_row, _honest):
    return httpx.ReadTimeout("slow")


def _answers(action, reason=None):
    def answer(_row, _honest):
        row = {"row": 0, "identity": NAME, "action": action, "reason": reason}
        return httpx.Response(200, json={"dry_run": False, "rows": [row]})

    return answer


def _nothing_stored(world):
    world.inventory.templates.clear()


def _changed(**changes):
    def change(world):
        world.inventory.templates[NAME] |= changes

    return change


def _as_it_is(_world):
    pass


SETTLED = {
    # How the import was answered, what inventory holds when the name is read: what is said of
    # the template, and what of a device that waits for it.
    "created": (None, _as_it_is, ("created", None), NOT_REACHED_TEXT),
    "created, then changed": (
        None,
        _changed(vendor="Juniper", modified_by=str(OTHER_ADMIN)),
        ("created", TEMPLATE_DIFFERS_TEXT),
        TEMPLATE_NOT_AS_REVIEWED_TEXT,
    ),
    "created, then another icon": (
        None,
        _changed(icon="x", modified_by=str(OTHER_ADMIN)),
        ("created", TEMPLATE_CHANGED_TEXT),
        TEMPLATE_NOT_AS_REVIEWED_TEXT,
    ),
    "created, then deleted": (
        None,
        _nothing_stored,
        ("created", TEMPLATE_GONE_TEXT),
        TEMPLATE_NOT_AS_REVIEWED_TEXT,
    ),
    "refused": (
        _answers("reject", TAKEN),
        _nothing_stored,
        ("refused", TAKEN),
        NO_TEMPLATE_TEXT,
    ),
    "the database failed, nothing stored": (
        _answers("reject", DATABASE_UNAVAILABLE_REASON),
        _nothing_stored,
        ("refused", DATABASE_UNAVAILABLE_REASON),
        NO_TEMPLATE_TEXT,
    ),
    "the database failed, stored all the same": (
        _answers("reject", DATABASE_UNAVAILABLE_REASON),
        _as_it_is,
        ("created", None),
        NOT_REACHED_TEXT,
    ),
    "lost, nothing stored": (
        _lost,
        _nothing_stored,
        ("not_known", LOST_TEMPLATE_TEXT),
        TEMPLATE_NOT_KNOWN_TEXT,
    ),
    "lost, stored": (_lost, _as_it_is, ("created", None), NOT_REACHED_TEXT),
    "lost, another person's": (
        _lost,
        _changed(created_by=str(OTHER_ADMIN)),
        ("refused", TAKEN),
        NO_TEMPLATE_TEXT,
    ),
    "lost, an older one of mine": (
        _lost,
        _changed(created_at="2026-01-01T00:00:00+00:00"),
        ("refused", TAKEN),
        NO_TEMPLATE_TEXT,
    ),
    "lost, one without a creator": (
        _lost,
        _changed(created_by=None),
        ("not_known", TEMPLATE_UNSURE_TEXT),
        TEMPLATE_NOT_KNOWN_TEXT,
    ),
    "not sent": (
        lambda *_: httpx.ConnectError("x"),
        _nothing_stored,
        ("not_tried", NOT_SENT_TEXT),
        NO_TEMPLATE_TEXT,
    ),
    "refused whole": (
        lambda *_: httpx.Response(403, json={"detail": "Admins only"}),
        _nothing_stored,
        ("not_tried", "The inventory refused the request: Admins only"),
        NO_TEMPLATE_TEXT,
    ),
    "changed instead of created": (
        _answers("update"),
        _as_it_is,
        ("changed_existing", CHANGED_EXISTING_TEMPLATE_TEXT),
        NO_TEMPLATE_TEXT,
    ),
}


async def _given_rows(plan: dict) -> dict:
    """The plan with three rows, one of them refused, as a plan of a template with devices on it
    will hold them, and the fingerprint that goes with them."""
    rows = [
        {
            "number": number,
            "name": f"leaf-{number}",
            "values": {"ip": f"10.0.0.{number}"},
            "waits_for": [],
            "marks": {"name": [], "values": {}, "from_template": [], "missing": []},
            "refused": "its name is taken" if number == 2 else None,
        }
        for number in (1, 2, 3)
    ]
    async with AsyncSessionLocal() as db:
        query = select(DevicePlan).where(DevicePlan.id == uuid.UUID(plan["id"]))
        stored = (await db.execute(query)).scalar_one()
        stored.rows, stored.device_count, stored.refused_count = rows, 3, 1
        stored.topology_type = "PHYSICAL"
        stored.fingerprint = fingerprint(flow.content_of(stored))
        await db.commit()
        return {**plan, "fingerprint": stored.fingerprint}


@pytest.mark.parametrize("has_rows", [False, True])
@pytest.mark.parametrize("answer, then, said, of_a_device", SETTLED.values(), ids=SETTLED)
async def test_each_end_of_a_template_is_said_truly_and_every_row_has_a_result(
    world, answer, then, said, of_a_device, has_rows
):
    plan = await world.template_plan()
    if has_rows:
        plan = await _given_rows(plan)

    def import_it(row, honest):
        then(world)
        return answer(row, honest) if answer else honest

    world.inventory.on_template_import = import_it
    writes = {**ONE_TEMPLATE, "devices": 2 if has_rows else 0}
    resp = await world.confirm_template(plan, writes=writes)
    assert resp.status_code == 200, resp.text
    done = resp.json()
    assert _end(done) == ("done", *said) and done["finished_at"]
    assert len(world.inventory.template_writes) == 1 and not world.inventory.writes
    is_found = said[0] == "created" and said[1] != TEMPLATE_GONE_TEXT
    stored_id = world.inventory.templates[NAME]["id"] if is_found else None
    assert done["new_template"]["template_id"] == stored_id
    expected = [(1, of_a_device), (2, "its name is taken"), (3, of_a_device)] if has_rows else []
    assert [(r["number"], r["reason"]) for r in done["rows"]] == expected
    assert all(row["result"] == "not_tried" for row in done["rows"])
    assert done["outcomes"] == ({"not_tried": 3} if has_rows else {})
    is_loud = said[0] == "changed_existing"
    assert (NAME in (done["problem"] or "")) == is_loud

    # Every later reader is told the same, and nothing is sent again.
    readers = [await world.get(plan), await world.get(plan, OTHER_ADMIN)]
    readers.append(await world.confirm_template(plan, writes=writes))
    for read in readers:
        assert read.status_code == 200 and {**read.json(), "mine": True} == done
    listed = await _listed(world, plan)
    assert (listed["state"], listed["outcomes"]) == ("done", done["outcomes"])
    assert listed["creates_template"] is True and "new_template" not in listed
    assert len(world.inventory.template_writes) == 1


async def test_a_template_not_known_is_looked_for_at_each_opening_and_never_sent_again(world):
    plan = await world.template_plan()

    def lose(row, _honest):
        world.inventory.templates.clear()
        return httpx.ReadTimeout("slow")

    world.inventory.on_template_import = lose
    done = (await world.confirm_template(plan)).json()
    assert _end(done) == ("done", "not_known", LOST_TEMPLATE_TEXT)
    world.inventory.on_templates = lambda *_: httpx.Response(500)
    assert (await world.get(plan)).json() == done
    world.inventory.on_templates = None
    # The import ends at last, after its answer was given up.
    made = world.inventory.store_template(world.inventory.template_writes[0][0])
    found = (await world.get(plan, OTHER_ADMIN)).json()
    assert _end(found) == ("done", "created", None)
    assert found["new_template"]["template_id"] == made["id"]
    assert found["finished_at"] == done["finished_at"]
    assert len(world.inventory.template_writes) == 1


@pytest.mark.parametrize("answer", [httpx.Response(500), httpx.ConnectError("x"), TimeoutError()])
async def test_a_created_template_that_cannot_be_read_back_is_read_at_the_next_opening(
    world, answer
):
    plan = await _given_rows(await world.template_plan())
    world.inventory.on_templates = lambda *_: answer
    writes = {**ONE_TEMPLATE, "devices": 2}
    done = (await world.confirm_template(plan, writes=writes)).json()
    assert _end(done) == ("done", "created", TEMPLATE_UNREAD_TEXT)
    assert done["new_template"]["template_id"] is None
    assert [row["reason"] for row in done["rows"]][::2] == [TEMPLATE_NOT_AS_REVIEWED_TEXT] * 2
    world.inventory.on_templates = None
    read = (await world.get(plan)).json()
    assert _end(read) == ("done", "created", None)
    assert read["new_template"]["template_id"] == world.inventory.templates[NAME]["id"]
    assert read["rows"] == done["rows"]


async def test_a_failure_of_the_database_is_the_reason_until_the_name_is_read(world):
    plan = await world.template_plan()

    def failed(row, _honest):
        world.inventory.templates.clear()
        return _answers("reject", DATABASE_UNAVAILABLE_REASON)(row, None)

    world.inventory.on_template_import = failed
    world.inventory.on_templates = lambda *_: httpx.Response(500)
    done = (await world.confirm_template(plan)).json()
    assert _end(done) == ("done", "not_known", TEMPLATE_DATABASE_FAILED_TEXT)
    world.inventory.on_templates = None
    read = (await world.get(plan)).json()
    assert _end(read) == ("done", "refused", DATABASE_UNAVAILABLE_REASON)


async def test_the_template_is_found_on_a_later_page_and_under_its_exact_name(world):
    plan = await world.template_plan()
    late = datetime.now(UTC) + timedelta(hours=1)
    for number in range(500):
        world.inventory.store_template({"name": f"{NAME} {number}"}, OTHER_ADMIN, at=late)
    for other in (NAME.lower(), f"{NAME} "):
        world.inventory.store_template({"name": other}, OTHER_ADMIN, at=late)
    done = (await world.confirm_template(plan)).json()
    assert _end(done) == ("done", "created", None)
    pages = [r.url.params for r in world.inventory.requests if r.url.path == "/templates"]
    assert [(p["skip"], p["limit"]) for p in pages] == [("0", "500"), ("500", "500")]


@pytest.mark.parametrize(
    "broken",
    [{"id": "x"}, {"created_at": None}, {"created_at": "2027-01-01T00:00:00"}, {"created_by": 1}],
)
async def test_a_template_answered_in_another_shape_says_nothing(world, broken):
    plan = await world.template_plan()

    def change(_row, _honest):
        world.inventory.templates[NAME] |= broken
        return httpx.ReadTimeout("slow")

    world.inventory.on_template_import = change
    done = (await world.confirm_template(plan)).json()
    assert _end(done) == ("done", "not_known", LOST_TEMPLATE_TEXT)


# --- A confirm that stopped -------------------------------------------------------------------


class Stopped(RuntimeError):
    """The process that served the confirm is gone."""


async def _gone(*_args, **_kwargs):
    raise Stopped


def _stop_while_the_request_is_out(_patch, world):
    def answer(*_):
        raise Stopped

    world.inventory.on_template_import = answer


def _stop_before_the_read_back(patch, _world):
    patch.setattr(flow, "_look_for_template", _gone)


def _stop_after_the_read_back(patch, _world):
    store_results = store.store_results

    async def last_one_is_lost(*args, steps_follow=False, **kwargs):
        if not steps_follow:
            raise Stopped
        return await store_results(*args, steps_follow=True, **kwargs)

    patch.setattr(store, "store_results", last_one_is_lost)


# Where the process stops: whether inventory got the request, and the words of the template and
# of its devices once the step's time is over.
STOPS = {
    "before the mark": (lambda p, _: p.setattr(store, "mark_confirmed", _gone), 0, None),
    "after the mark, before the request": (
        lambda p, _: p.setattr(inventory, "send_template_import", _gone),
        0,
        ("not_known", LOST_TEMPLATE_TEXT),
    ),
    "while the request is out": (_stop_while_the_request_is_out, 1, ("created", None)),
    "after the answer, before its end is stored": (
        lambda p, _: p.setattr(store, "store_results", _gone),
        1,
        ("created", None),
    ),
    "after its end is stored, before the read": (_stop_before_the_read_back, 1, ("created", None)),
    "after the read": (_stop_after_the_read_back, 1, ("created", None)),
}


@pytest.mark.parametrize("first", ["the list", "a reader"])
@pytest.mark.parametrize("how, writes, said", STOPS.values(), ids=STOPS)
async def test_a_confirm_that_stopped_says_what_inventory_holds(world, how, writes, said, first):
    plan = await _given_rows(await world.template_plan())
    counts = {**ONE_TEMPLATE, "devices": 2}
    with pytest.MonkeyPatch.context() as patch, pytest.raises(Stopped):
        how(patch, world)
        await world.confirm_template(plan, writes=counts)
    world.inventory.on_template_import = None
    assert len(world.inventory.template_writes) == writes
    if said is None:
        assert (await world.get(plan)).json()["state"] == "open"
        done = (await world.confirm_template(plan, writes=counts)).json()
        assert _end(done) == ("done", "created", None)
        return

    async def every_reader() -> list[dict]:
        answers = [await world.get(plan), await world.get(plan, OTHER_ADMIN)]
        answers.append(await world.confirm_template(plan, writes=counts))
        assert [resp.status_code for resp in answers] == [200] * 3
        return [{**resp.json(), "mine": None} for resp in answers]

    await let_time_pass(AsyncSessionLocal, plan, INSIDE_THE_STEP)
    for read in await every_reader():
        assert _end(read) == ("confirmed", None, None) and read["finished_at"] is None
        assert [row["result"] for row in read["rows"]] == [None] * 3
    await let_time_pass(AsyncSessionLocal, plan, PAST_THE_STEP - INSIDE_THE_STEP)
    if first == "the list":
        listed = await _listed(world, plan)
        assert (listed["state"], listed["outcomes"]) == ("done", {"not_tried": 3})
    read, *others = await every_reader()
    assert _end(read) == ("done", *said)
    # The first reader that opens it says when it was done, and each row why it was not tried.
    assert read["finished_at"] and all(other == read for other in others)
    reasons = [NOT_REACHED_TEXT, "its name is taken", NOT_REACHED_TEXT]
    assert [(r["result"], r["reason"]) for r in read["rows"]] == [("not_tried", r) for r in reasons]
    holds = NAME in world.inventory.templates
    assert holds == (said[0] == "created") and len(world.inventory.template_writes) == writes
    assert (await _listed(world, plan))["finished_at"] == read["finished_at"]


@pytest.mark.parametrize("first", ["the list", "a reader"])
async def test_a_stopped_plan_with_nothing_left_to_learn_still_says_when_it_was_done(world, first):
    """Its template was refused, so no row and no template is looked for."""
    plan = await _given_rows(await world.template_plan())
    world.inventory.on_template_import = _answers("reject", TAKEN)
    counts = {**ONE_TEMPLATE, "devices": 2}
    with pytest.MonkeyPatch.context() as patch, pytest.raises(Stopped):
        _stop_before_the_read_back(patch, world)
        await world.confirm_template(plan, writes=counts)
    await let_time_pass(AsyncSessionLocal, plan, PAST_THE_STEP)
    asked = len(world.inventory.requests)
    if first == "the list":
        assert (await _listed(world, plan))["state"] == "done"
    read = (await world.get(plan, OTHER_ADMIN)).json()
    assert _end(read) == ("done", "refused", TAKEN) and read["finished_at"]
    assert read["outcomes"] == {"not_tried": 3}
    assert (await world.get(plan, OTHER_ADMIN)).json() == read
    assert len(world.inventory.requests) == asked


async def test_the_step_is_on_record_when_its_request_arrives(world):
    plan, seen = await world.template_plan(), []

    async def look(_row, honest):
        stored = await _stored(plan)
        [(name, step)] = read_steps(stored.steps).items()
        seen.append((stored.state, stored.confirmed_by, stored.confirmed_by_name, name, step.end))
        seen.append((step.runs_until - step.sent_at).total_seconds())
        return honest

    world.inventory.on_template_import = look
    assert (await world.confirm_template(plan)).status_code == 200
    assert seen == [("confirmed", ADMIN, "ada", TEMPLATE, None), 150.0]


@pytest.mark.parametrize("closed_first", [True, False])
async def test_a_confirm_held_up_past_its_time_sends_no_template(world, monkeypatch, closed_first):
    monkeypatch.setattr(inventory, "IMPORT_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(flow, "SETTLE_DEADLINE_SECONDS", 0.01)
    plan, mark, closed = await world.template_plan(), store.mark_confirmed, []

    async def held_up(*args, **kwargs):
        deadline = await mark(*args, **kwargs)
        await let_time_pass(AsyncSessionLocal, plan)
        await asyncio.sleep(0.07)
        if closed_first:
            closed.append(_end((await world.get(plan)).json()))
        return deadline

    monkeypatch.setattr(store, "mark_confirmed", held_up)
    late = (await world.confirm_template(plan)).json()
    assert not world.inventory.template_writes
    assert closed == ([("done", "not_known", LOST_TEMPLATE_TEXT)] if closed_first else [])
    assert _end(late) == ("done", "not_tried", HELD_UP_TEXT)
    assert (await world.get(plan)).json() == late


@pytest.mark.parametrize("limit, deadline, ends", [(5.0, 0.1, 0.1), (0.1, 5.0, 0.1)])
async def test_the_request_ends_by_the_steps_time_or_its_own(
    world, monkeypatch, limit, deadline, ends
):
    """One that left and ran out of time is lost, and never called held up."""
    monkeypatch.setattr(inventory, "IMPORT_TIMEOUT_SECONDS", limit)

    async def never(*_):
        await asyncio.Event().wait()

    world.inventory.on_template_import = never
    began, now = time.monotonic(), asyncio.get_running_loop().time()
    bearer = headers()["Authorization"].split()[1]
    row = {"name": "T"}
    end = await inventory.send_template_import(bearer, row, deadline=now + deadline)
    assert type(end) is TimeoutError and ends <= time.monotonic() - began < ends + 2
    late = await inventory.send_template_import(bearer, row, deadline=now)
    assert isinstance(late, inventory.HeldUp) and len(world.inventory.template_writes) == 1


async def test_a_second_confirm_sends_no_second_template(world):
    plan = await world.template_plan()
    first = (await world.confirm_template(plan)).json()
    assert (await world.confirm_template(plan)).json() == first
    assert len(world.inventory.template_writes) == 1


# --- What the routes that were there before say of such a plan -----------------------------------


@pytest.mark.parametrize("is_done", [False, True])
async def test_the_other_routes_answer_a_plan_without_devices_on_purpose(world, is_done):
    plan = await world.template_plan()
    if is_done:
        plan = (await world.confirm_template(plan)).json()
    asked = len(world.inventory.requests)
    refine = await world.client.post(
        f"/admin/plans/{plan['id']}/refine", json={"remark": "x"}, headers=headers()
    )
    assert _refusal(refine) == (409, "plan_has_no_devices") and not world.model.calls
    again = await world.client.post(f"/admin/plans/{plan['id']}/again", headers=headers())
    assert _refusal(again) == (409, "nothing_left" if is_done else "plan_not_finished")
    # A table still needs a stored template, and no plan stands in its place.
    for path in ("/table", "/table/columns"):
        form = {"plan_id": plan["id"], "topology_type": "PHYSICAL", "header_line": "1"}
        table = await world.client.post(
            f"/admin/plans{path}", data=form, files={"file": b"name\na"}, headers=headers()
        )
        assert table.status_code == 422 and "template_id" in table.text
    assert len(world.inventory.requests) == asked and await _count() == 1
    listed = await _listed(world, plan)
    parts = ("id", "state", "template_name", "creates_template", "topology_type", "devices")
    assert {key: listed[key] for key in parts} == {key: plan[key] for key in parts}
    assert (await world.get(plan)).json() == plan


async def test_an_open_plan_of_a_template_is_its_persons_alone(world):
    plan = await world.template_plan()
    other = headers(person=OTHER_ADMIN)
    assert _refusal(await world.get(plan, OTHER_ADMIN)) == (404, "plan_not_found")
    assert _refusal(await world.confirm_template(plan, other)) == (404, "plan_not_found")
    resp = await world.client.get("/admin/plans", headers=other)
    assert resp.json()["items"] == []


async def test_a_stored_plan_reads_back_and_confirms_from_its_json_alone(world):
    """Numbers, signs, and letters of every kind, through the store and the import's file."""
    fields = [
        given_field("n", "number", default=2**53 + 1),
        given_field("m", "number", default=0.1),
        given_field("s", default="caf\u00e9 \U0001f98c\u200b <b>"),
        given_field("nul", default="a\x00b"),
    ]
    plan = await world.template_plan(name=" T\u00e9 ", sections=[{"name": "A", "fields": fields}])
    assert (await world.get(plan)).json() == plan
    done = (await world.confirm_template(plan)).json()
    assert _end(done) == ("done", "created", None)
    [[row]] = world.inventory.template_writes
    assert json.dumps(row) == json.dumps(
        {k: v for k, v in (await _stored(plan)).new_template.items() if k != "driver_id"}
    )
