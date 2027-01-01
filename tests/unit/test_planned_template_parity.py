"""A planned template beside inventory's own code (AI-NEW-11, AI-NEW-15, issue #2622).

ai-orchestrator plans the template a person sends, sends its row to inventory, and goes on only
when the template it reads back equals the plan. Here generated templates go through both real
sides, each in a subprocess of its own, since both packages are named `app`: the plan and its
row are ai-orchestrator's; the schema, the rehearsal, the create-only import, and the answer of
`GET /templates` are inventory's, on a SQLite database of its own.

What is compared: a template inventory's schema takes, answered for honestly and without a
password default, becomes a plan, and the rehearsal and the import create it; what is stored is
what the schema alone would have stored; and what inventory answers equals the plan, every
time. The two sides' names for a field's parts and kinds, for a hypervisor's driver, and for a
taken name are held equal too. What is not: the HTTP layer, and PostgreSQL.
"""

from __future__ import annotations

import json
import os
import random
import subprocess
import sys
from functools import lru_cache

from tests.unit.test_api_pages_wiring import _ENV, SERVICES_DIR

TEMPLATES = 2000
DRIVER_ID = "d21e0000-0000-4000-8000-000000000001"

_PLAN = """
import json, sys
from pydantic import ValidationError
from app.services.device_plan import PlanRefused
from app.services.device_plan_template import (
    Driver, GivenField, PlainField, TemplatePlanRequest, import_row, planned_sections,
    planned_template, HYPERVISOR_DRIVER, FieldKind,
)
from app.services.device_plan_template_ends import TEMPLATE_NAME_TAKEN_TEXT
from typing import get_args

def planned(given):
    try:
        asked = TemplatePlanRequest.model_validate(given)
        driver = Driver(asked.driver_id, "eos-ssh", "L2")
        made = planned_template(asked, planned_sections(asked.sections), driver)
    except PlanRefused as exc:
        return {"refused": exc.code}
    except ValidationError as exc:
        return {"refused": "shape"}
    return {"stored": made.stored(), "row": import_row(made)}

print(json.dumps({
    "kinds": get_args(FieldKind),
    "given": sorted(GivenField.model_fields),
    "planned": sorted(PlainField.model_fields),
    "hypervisor": HYPERVISOR_DRIVER,
    "taken": TEMPLATE_NAME_TAKEN_TEXT.format(name="x"),
    "plans": [planned(given) for given in json.load(sys.stdin)],
}))
"""

_STORE = """
import asyncio, importlib, json, logging, pkgutil, sys, uuid
import app.models
for module in pkgutil.iter_modules(app.models.__path__, prefix="app.models."):
    importlib.import_module(module.name)
from typing import get_args
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from app.database import Base
from app.models.driver_package import ConnectionType, DriverPackage
from app.models.template import DeviceTemplate
from app.routers.templates import _template_to_response
from app.schemas.template import FieldDefinition, TemplateCreate
from app.services.bulk_service import import_templates, rehearse_import
from app.services.template_service import template_name_taken_detail

logging.disable(logging.CRITICAL)
WHO = uuid.uuid4()

def schema_takes(given):
    try:
        made = TemplateCreate.model_validate(given)
    except ValidationError:
        return None
    return json.loads(made.model_dump_json())

async def main(asked):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    judged = []
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        db.add(DriverPackage(
            id=uuid.UUID(asked["driver_id"]), name="eos-ssh", connection_type="L2",
            filename="d.zip", storage_key="k", size_bytes=1, sha256="0" * 64, uploaded_by="x",
        ))
        await db.commit()
        for given, row in asked["templates"]:
            found = {"schema": schema_takes(given)}
            judged.append(found)
            if row is None:
                continue
            both = json.dumps({"templates": [row], "devices": []}).encode()
            rehearsed = await rehearse_import(db, both, WHO, "ada")
            found["rehearsed"] = rehearsed.templates.rows[0].action
            found["reason"] = rehearsed.templates.rows[0].reason
            done = await import_templates(db, json.dumps([row]).encode(), "json", False, WHO, True)
            found["imported"] = done.rows[0].action
            if done.rows[0].action == "create":
                query = select(DeviceTemplate).where(DeviceTemplate.name == row["name"])
                stored = (await db.execute(query)).scalar_one()
                answer = _template_to_response(stored, redact=False)
                found["answer"] = json.loads(answer.model_dump_json())
                await db.delete(stored)
                await db.commit()
    print(json.dumps({
        "kinds": get_args(FieldDefinition.model_fields["type"].annotation),
        "field": sorted(FieldDefinition.model_fields),
        "hypervisor": ConnectionType.HYPERVISOR.value,
        "taken": template_name_taken_detail("x"),
        "judged": judged,
    }))

asyncio.run(main(json.load(sys.stdin)))
"""

_COMPARE = """
import json, sys
from app.services.device_plan_template import PlannedTemplate, is_as_planned
print(json.dumps([
    is_as_planned(PlannedTemplate.read(stored), answer) for stored, answer in json.load(sys.stdin)
]))
"""

_WORDS = ["ip", "Rack 4", "password", "snmp_community", "é\u4e2d", "\U0001f98c", "<b>x</b>"]
_ODD = ["", " ", "x\n", "nul\x00", "a\u200bb", " edge ", "x" * 255, "x" * 256, "user_id", "unknown"]
_NUMBERS = [0, -0.0, 1, 22, 22.0, 0.1, -3, 2**53 + 1, 1e300, 1.5e-9, True]


def templates() -> list[dict]:
    """Bodies of `POST /admin/plans/template`, most of them such as inventory takes, with an
    honest answer for each field. Some hold a default for a password."""
    rng = random.Random(2622)

    def text() -> str:
        return rng.choice(_WORDS if rng.random() < 0.96 else _ODD)

    def field(number: int) -> dict:
        kind = rng.choice(["string", "number", "boolean", "dropdown", "password"])
        secret = kind == "password" or rng.random() < 0.1
        made = {"key": f"k{number}" if rng.random() < 0.97 else text()}
        made |= {"label": rng.choice([text(), *_ODD]), "type": kind, "secret": secret}
        if kind == "boolean" and not secret and rng.random() < 0.7:
            del made["secret"]
        if rng.random() < 0.5:
            made["required"] = rng.choice([True, False, "yes", 0])
        if secret:
            if rng.random() < 0.05:
                made["default"] = text()
            return made
        if kind == "dropdown":
            made["options"] = [text() for _ in range(rng.randrange(1, 4))]
        elif rng.random() < 0.02:
            made["options"] = []
        default = {
            "string": text(),
            "number": rng.choice(_NUMBERS),
            "boolean": rng.random() < 0.5,
            "dropdown": next(iter(made.get("options") or [""])),
        }
        if rng.random() < 0.6:
            made["default"] = default[kind] if rng.random() < 0.98 else rng.choice(["x", 1, False])
        return made

    found = []
    for number in range(TEMPLATES):
        sections = [{"name": text(), "fields": []} for _ in range(rng.randrange(1, 4))]
        for index in range(rng.choice([0, 1, 2, 5, 70])):
            rng.choice(sections)["fields"].append(field(index))
        given = {"name": f"T{number}" if rng.random() < 0.95 else text()}
        given |= {"driver_id": DRIVER_ID, "vendor": text(), "model": text(), "sections": sections}
        for part in ("part_number", "description"):
            if rng.random() < 0.7:
                given[part] = rng.choice([None, text(), ""])
        if rng.random() < 0.5:
            given["exclusive"] = rng.random() < 0.5
        found.append(given)
    return found


def _for_inventory(given: dict) -> dict:
    """The same template as a person would send it to `POST /templates` by hand."""

    def field(made: dict) -> dict:
        plain = {key: value for key, value in made.items() if key != "secret"}
        return {**plain, "type": "password"} if made.get("secret") else plain

    sections = [{**s, "fields": [field(f) for f in s["fields"]]} for s in given["sections"]]
    return {**given, "sections": sections}


def _run(service: str, script: str, asked) -> dict:
    env = {**os.environ, **_ENV, "DB_SCHEMA": ""}
    env.pop("VIRTUAL_ENV", None)
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=SERVICES_DIR / service,
        env=env,
        input=json.dumps(asked),
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, f"{service}: {result.stderr[-3000:]}"
    return json.loads(result.stdout.strip().splitlines()[-1])


@lru_cache(maxsize=None)
def _both() -> tuple[dict, dict]:
    given = templates()
    orchestrator = _run("ai-orchestrator", _PLAN, given)
    pairs = [
        [_for_inventory(body), plan.get("row")]
        for body, plan in zip(given, orchestrator["plans"], strict=True)
    ]
    inventory = _run("inventory", _STORE, {"driver_id": DRIVER_ID, "templates": pairs})
    return orchestrator, inventory


def test_every_template_inventory_takes_makes_a_plan_and_is_created_as_it_was_sent():
    orchestrator, inventory = _both()
    created = refused_for_a_default = 0
    for plan, judged in zip(orchestrator["plans"], inventory["judged"], strict=True):
        taken = judged["schema"]
        if taken is None:
            # Not by another way either, but for a part number of no text, which an import
            # reads as none.
            is_blank_part = plan.get("row", {}).get("part_number", "") is None
            assert "refused" in plan or judged["rehearsed"] == "reject" or is_blank_part
            continue
        fields = [f for section in taken["sections"] for f in section["fields"]]
        secrets = {f["key"] for f in fields if f["type"] == "password"}
        if any(f["type"] == "password" and f["default"] is not None for f in fields):
            assert plan["refused"] in ("password_field_has_a_value", "field_answers_differ")
            refused_for_a_default += 1
            continue
        if any(f["type"] != "password" and f["key"] in secrets for f in fields):
            assert plan["refused"] == "field_answers_differ"
            continue
        assert "stored" in plan, (taken, plan)
        assert (judged["rehearsed"], judged["imported"]) == ("create", "create"), judged
        kept = {key: judged["answer"][key] for key in taken}
        assert kept == {**taken, "description": taken["description"] or None}
        created += 1
    # The generator reaches both, often.
    assert created > TEMPLATES * 0.4 and refused_for_a_default > 20


def test_a_template_as_inventory_stored_it_equals_its_plan_every_time():
    orchestrator, inventory = _both()
    pairs = [
        [plan["stored"], judged["answer"]]
        for plan, judged in zip(orchestrator["plans"], inventory["judged"], strict=True)
        if "answer" in judged
    ]
    assert len(pairs) > TEMPLATES * 0.4
    assert all(_run("ai-orchestrator", _COMPARE, pairs))


def test_the_rehearsal_and_the_import_say_the_same_of_every_planned_template():
    _, inventory = _both()
    judged = [found for found in inventory["judged"] if "rehearsed" in found]
    assert {found["rehearsed"] for found in judged} == {"create", "reject"}
    assert all(found["rehearsed"] == found["imported"] for found in judged)


def test_both_services_name_the_parts_the_kinds_and_the_refusals_alike():
    orchestrator, inventory = _both()
    for name in ("kinds", "hypervisor", "taken"):
        assert orchestrator[name] == inventory[name], name
    # What is planned of a field is all inventory has of one, and the request asks one thing more.
    assert orchestrator["planned"] == inventory["field"]
    assert set(orchestrator["given"]) - set(inventory["field"]) == {"secret"}
