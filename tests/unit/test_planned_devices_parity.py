"""Devices on a planned template beside inventory's own code (AI-NEW-19, AI-NEW-21, issue #2622).

ai-orchestrator rehearses the devices of a plan together with the template the plan creates, and
its confirm then creates the two in two requests. Here generated templates with generated devices
on them go through both services' real code, each in a subprocess of its own as in
`test_planned_template_parity.py`: the rows and the two bodies are ai-orchestrator's; the
rehearsal, the two create-only imports, and what is stored are inventory's, on a SQLite database
of its own for each run.

What is compared: a device the rehearsal took is created by the confirm's second request, on the
template its first one created, with the plan's values and the typed passwords; a device it
refused is not in that request; and of a template inventory refuses no device is judged on a
stored one of the name. What is not: the HTTP layer, and PostgreSQL.
"""

from __future__ import annotations

import random
from functools import lru_cache

from tests.unit.test_planned_template_parity import DRIVER_ID, _run, templates

# Of the generated templates those that make a plan, as many as are wanted here.
PLANS = 400
TYPED = "typed-cred"
OLD_DEVICE, OLD_TEMPLATE = "old-device", "old-template"

_REHEARSE = """
import json, sys
from pydantic import ValidationError
from app.services.device_plan import (
    DraftedDevice, KnownText, PlanRefused, model_fields, plan_rows, usable_template_fields,
)
from app.services.device_plan_bodies import rehearsal_items
from app.services.device_plan_template import (
    Driver, TemplatePlanRequest, import_row, planned_sections, planned_template,
)

def planned(given, devices):
    try:
        asked = TemplatePlanRequest.model_validate(given)
        made = planned_template(
            asked, planned_sections(asked.sections), Driver(asked.driver_id, "eos-ssh", "L2")
        )
        fields = usable_template_fields(made.stored())
    except (PlanRefused, ValidationError):
        return None
    plain = {f.key for f in model_fields(fields)}
    drafted = [
        DraftedDevice(d["name"], {k: v for k, v in d["values"].items() if k in plain})
        for d in devices
    ]
    rows = plan_rows(drafted, fields, KnownText(""))
    return {
        "template": import_row(made),
        "rows": rows,
        "rehearsed": rehearsal_items(rows, made.name, "PHYSICAL"),
    }

print(json.dumps([planned(*pair) for pair in json.load(sys.stdin)]))
"""

_CONFIRM = """
import json, sys
from app.services.device_plan import with_refusals
from app.services.device_plan_bodies import confirmed_items
from app.services.device_plan_rehearsal import _reasons
from app.services.device_plan_results import read_report

def confirmed(plan, report, typed):
    rows = plan["rows"]
    judged = read_report(report, [row["name"] for row in rows], dry_run=True)
    rows = with_refusals(rows, _reasons(rows, judged))
    passwords = {key: typed for row in rows for key in row["waits_for"]}
    items = confirmed_items(rows, plan["template"]["name"], "PHYSICAL", passwords, {})
    return {"rows": rows, "items": items}

plans, reports, typed = json.load(sys.stdin)
print(json.dumps([confirmed(*pair, typed) for pair in zip(plans, reports, strict=True)]))
"""

_INVENTORY = """
import asyncio, importlib, json, logging, pkgutil, sys, uuid
import app.models
for module in pkgutil.iter_modules(app.models.__path__, prefix="app.models."):
    importlib.import_module(module.name)
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from app.database import Base
from app.models.device import Device
from app.models.driver_package import DriverPackage
from app.models.template import DeviceTemplate
from app.services.bulk_service import import_devices, import_templates, rehearse_import

logging.disable(logging.CRITICAL)
WHO = uuid.uuid4()

def file(content):
    return json.dumps(content).encode()

async def main(asked):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    found = []
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        db.add(DriverPackage(
            id=uuid.UUID(asked["driver_id"]), name="eos-ssh", connection_type="L2",
            filename="d.zip", storage_key="k", size_bytes=1, sha256="0" * 64, uploaded_by="x",
        ))
        await db.commit()
        # What was there before: a template without a field, and a device on it.
        old = {"name": asked["old_template"], "driver_name": "eos-ssh", "vendor": "v", "model": "m"}
        old["sections"] = [{"name": "A", "fields": []}]
        made = await import_templates(db, file([old]), "json", False, WHO, True)
        assert made.created == 1, made
        device = {"template_name": old["name"], "topology_type": "PHYSICAL", "field_data": {}}
        devices = [{"name": asked["old_device"], **device}]
        made = await import_devices(db, file(devices), "json", False, WHO, "ada", True)
        assert made.created == 1, made
        for template, devices in asked["plans"]:
            if asked["rehearse"]:
                both = file({"templates": [template], "devices": devices})
                report = await rehearse_import(db, both, WHO, "ada")
                found.append(json.loads(report.model_dump_json()))
                continue
            made = await import_templates(db, file([template]), "json", False, WHO, True)
            sent = await import_devices(db, file(devices), "json", False, WHO, "ada", True)
            query = select(DeviceTemplate.id).where(DeviceTemplate.name == template["name"])
            template_id = (await db.execute(query)).scalar_one()
            stored = (await db.execute(
                select(Device).where(Device.name != asked["old_device"])
            )).scalars().all()
            found.append({
                "template": made.rows[0].action,
                "devices": [row.action for row in sent.rows],
                "stored": {
                    d.name: [d.template_id == template_id, d.field_data] for d in stored
                },
            })
            for model, name in ((Device, asked["old_device"]), (DeviceTemplate, old["name"])):
                await db.execute(delete(model).where(model.name != name))
            await db.commit()
            db.expunge_all()
    print(json.dumps(found))

asyncio.run(main(json.load(sys.stdin)))
"""


def _devices(rng: random.Random, template: dict) -> list[dict]:
    """Up to five devices with values for the template's fields, most of them of the right kind.
    Some have no name, one somebody has, or one of this list."""
    fields = {f["key"]: f for section in template["sections"] for f in section["fields"]}

    def value(field: dict):
        honest = {
            "string": "10.0.0.1",
            "number": rng.choice([22, 1.5, -3]),
            "boolean": rng.random() < 0.5,
            "dropdown": rng.choice(field.get("options") or ["x"]),
        }
        return honest.get(field["type"]) if rng.random() < 0.97 else rng.choice(["x", 1, True])

    made = []
    for number in range(rng.randrange(1, 6)):
        names = [f"d-{number}"] * 12 + ["d-0", OLD_DEVICE, "", f" d-{number} "]
        given = {key: value(f) for key, f in fields.items() if rng.random() < 0.93}
        values = {key: v for key, v in given.items() if v not in (None, "")}
        made.append({"name": rng.choice(names), "values": values})
    return made


@lru_cache(maxsize=None)
def _through_both() -> list[tuple[dict, dict, dict, dict]]:
    """Of each plan: what was rehearsed, the rehearsal's answer, what was confirmed, and what
    became of it."""
    rng = random.Random(2622)
    given = [[template, _devices(rng, template)] for template in templates()]
    # Now and then the name is one inventory has.
    for template, _ in given[::20]:
        template["name"] = OLD_TEMPLATE
    plans = [plan for plan in _run("ai-orchestrator", _REHEARSE, given) if plan][:PLANS]

    def inventory(rehearse: bool, bodies: list) -> list[dict]:
        before = {"old_device": OLD_DEVICE, "old_template": OLD_TEMPLATE}
        asked = {"driver_id": DRIVER_ID, "rehearse": rehearse, "plans": bodies, **before}
        return _run("inventory", _INVENTORY, asked)

    judged = inventory(True, [[plan["template"], plan["rehearsed"]] for plan in plans])
    reports = [report["devices"] for report in judged]
    confirmed = _run("ai-orchestrator", _CONFIRM, [plans, reports, TYPED])
    is_good = [report["templates"]["rows"][0]["action"] == "create" for report in judged]
    bodies = [
        [plan["template"], done["items"]]
        for plan, done, good in zip(plans, confirmed, is_good, strict=True)
        if good
    ]
    ends = iter(inventory(False, bodies))
    return [
        (plan, report, done, next(ends) if good else {})
        for plan, report, done, good in zip(plans, judged, confirmed, is_good, strict=True)
    ]


def test_what_the_rehearsal_took_is_created_on_the_plans_own_template_as_it_was_shown():
    created = refused = 0
    for plan, _, done, end in _through_both():
        if not end:
            continue
        rows = [row for row in done["rows"] if row["refused"] is None]
        refused += len(done["rows"]) - len(rows)
        assert [item["name"] for item in done["items"]] == [row["name"] for row in rows]
        assert end["template"] == "create"
        assert end["devices"] == ["create"] * len(rows), (plan, end)
        assert len(end["stored"]) == len(rows)
        for row in rows:
            is_on_it, values = end["stored"][row["name"]]
            typed = dict.fromkeys(row["waits_for"], TYPED)
            shown = {**row["values"], **typed}
            assert is_on_it and {key: values[key] for key in shown} == shown
            created += 1
    # The generator reaches both, often.
    assert created > PLANS and refused > PLANS / 10


def test_no_device_is_judged_on_a_stored_template_of_the_planned_name():
    """With the template refused every device of a free name is refused for it, and nothing of
    the stored template, which has no fields, is taken for the planned one's."""
    seen = 0
    for plan, report, _, end in _through_both():
        if plan["template"]["name"] != OLD_TEMPLATE:
            continue
        assert not end and report["templates"]["rows"][0]["action"] == "reject"
        rows = report["devices"]["rows"]
        assert all(row["action"] == "reject" for row in rows)
        free = [row for row in rows if row["identity"] not in (None, OLD_DEVICE)]
        said = {row["reason"] for row in free}
        assert said <= {f"its template '{OLD_TEMPLATE}' was refused in the same file"}
        seen += bool(free)
    assert seen > 5
