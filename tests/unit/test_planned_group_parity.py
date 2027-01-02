"""A planned device group beside inventory's own code (issue #2622).

ai-orchestrator judges the name and the description of a group when it is planned, and inventory
judges them when it is created: nothing rehearses a group. So ai-orchestrator holds copies of
inventory's bounds (INV-GRP-2, INV-GRP-4, INV-GRP-17) and of its rule for two equal names. Here
the same requests go through both real sides, each in a subprocess of its own, since both
packages are named `app`; inventory works on a SQLite database of its own.

What is compared: a group ai-orchestrator plans is one inventory takes, with the name and the
description as they were planned, and one it refuses for its bounds is one inventory refuses
too, or would have stored with a space at an end; a name it calls taken is one inventory answers
409 for, and one it calls free is created; and inventory's real answers of the create, the list,
the detail, and the bulk add read as what they are. What is not compared: the HTTP layer, and
PostgreSQL, whose unique index compares bytes as SQLite's does
(`tests/integration/test_admin_assistant_groups.py` creates odd names there).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from functools import lru_cache

from tests.unit.test_api_pages_wiring import _ENV, SERVICES_DIR

_PLAN = """
import json, sys, uuid
from datetime import UTC, datetime, timedelta
from pydantic import ValidationError
from app.services import device_plan_groups as groups
from app.services.device_plan import PlanRefused
import httpx

asked = json.load(sys.stdin)
out = {
    "name": groups.GROUP_NAME_MAX_LENGTH,
    "description": groups.GROUP_DESCRIPTION_MAX_LENGTH,
    "devices": groups.GROUP_DEVICES_MAX,
    "taken": groups.GROUP_NAME_TAKEN_TEXT.format(name="x"),
}
rows = [{"number": 1, "refused": None}]
if "given" in asked:
    out["planned"], stored = [], []
    for given in asked["given"]:
        try:
            group = groups.GivenGroup.model_validate({**given, "devices": "all"})
        except ValidationError:
            out["planned"].append("shape")
            continue
        [planned] = groups.planned_groups([group], rows)
        body = groups.PlannedGroup(**planned).body()
        try:
            groups.refuse_taken([group], stored)
        except PlanRefused:
            out["planned"].append({"body": body, "free": False})
            continue
        stored.append(group.name)
        out["planned"].append({"body": body, "free": True})
else:
    who, planned = uuid.UUID(asked["who"]), groups.PlannedGroup("Real", "d", [1])
    made = groups.end_of_create(planned, httpx.Response(201, json=asked["created"]), who)
    found = groups.found_group(asked["listed"])
    lost = groups.StepEnd(groups.Outcome.NOT_KNOWN)
    settled = groups.settled_group(
        planned, lost, found, who, datetime.now(UTC) - timedelta(hours=1)
    )
    ids = {1: asked["device"]}
    added = groups.end_of_add(ids, {}, httpx.Response(200, json=asked["added"]))
    inside = {d["device_id"] for d in asked["detail"]["devices"]}
    out["fillable"] = [groups.fillable_id(made), groups.fillable_id(settled)]
    out["added"] = added.rows[1].outcome.value
    out["inside"] = groups.settled_members(ids, lost, inside).rows[1].outcome.value
    later = groups.found_group(asked["listed_later"])
    out["later"] = groups.fillable_id(
        groups.settled_group(planned, lost, later, who, datetime.now(UTC) - timedelta(hours=1))
    )
print(json.dumps(out))
"""

_STORE = """
import asyncio, importlib, json, logging, pkgutil, sys, uuid
import app.models
for module in pkgutil.iter_modules(app.models.__path__, prefix="app.models."):
    importlib.import_module(module.name)
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from app.database import Base
from app.models.device import Device
from app.models.driver_package import DriverPackage
from app.models.template import DeviceTemplate
from app.routers import device_groups as routes
from app.schemas.device_group import BulkDeviceIds, DeviceGroupCreate, DEVICE_GROUP_NAME_MAX_LENGTH

logging.disable(logging.CRITICAL)
WHO = uuid.uuid4()
ADMIN = {"sub": str(WHO), "role": "admin"}

def bound(model, name):
    parts = [m for m in model.model_json_schema()["properties"][name].get("anyOf", [{}])]
    own = model.model_json_schema()["properties"][name]
    return next(p[k] for p in [own, *parts] for k in ("maxLength", "maxItems") if k in p)

async def create(db, given):
    try:
        body = DeviceGroupCreate.model_validate(given)
    except ValidationError:
        return "shape"
    try:
        made = await routes.create_device_group_endpoint(body, db, ADMIN)
    except HTTPException as exc:
        return {"status": exc.status_code, "detail": exc.detail}
    return {"status": 201, "answer": json.loads(made.model_dump_json())}

async def main(asked):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        out = {
            "name": DEVICE_GROUP_NAME_MAX_LENGTH,
            "schema_name": bound(DeviceGroupCreate, "name"),
            "description": bound(DeviceGroupCreate, "description"),
            "devices": bound(BulkDeviceIds, "device_ids"),
            "created": [await create(db, body) for body in asked],
            "who": str(WHO),
        }
        template = DeviceTemplate(name="t", vendor="v", model="m", sections=[])
        db.add(template)
        await db.flush()
        device = Device(name="d", template_id=template.id, topology_type="PHYSICAL", field_data={})
        db.add(device)
        await db.commit()
        device_id = device.id
        made = (await create(db, {"name": "Real", "description": "d"}))["answer"]
        key = uuid.UUID(made["id"])

        async def listed():
            page = await routes.list_device_groups_endpoint(0, 500, db, ADMIN)
            [item] = [i for i in page.items if i.id == key]
            return json.loads(item.model_dump_json())

        before = await listed()
        db.expire_all()
        added = await routes.bulk_add_devices_endpoint(
            key, BulkDeviceIds(device_ids=[device_id]), db, ADMIN
        )
        db.expire_all()
        detail = await routes.get_device_group_endpoint(key, db, ADMIN)
        again = await create(db, {"name": "x"}), await create(db, {"name": "x"})
        out["real"] = {
            "who": str(WHO), "device": str(device_id), "created": made, "listed": before,
            "added": json.loads(added.model_dump_json()),
            "detail": json.loads(detail.model_dump_json()),
            "listed_later": await listed(),
        }
        out["taken"] = again[1]["detail"]
    print(json.dumps(out))

asyncio.run(main(json.load(sys.stdin)))
"""

_NAMES = [
    *(
        "Lab",
        "lab",
        "LAB",
        "Lab ",
        " Lab",
        "\u00a0Lab\u2003",
        "Lab\n",
        "L ab",
        "L  ab",
        "L\u00a0ab",
    ),
    *("Stra\u00dfe", "STRASSE", "\u00e9", "e\u0301", "\u00c9", "\u212b", "\u00c5", "A\u030a"),
    *("\u0130", "i", "I", "\u0131", "\ufb01", "fi", "\uff21", "A", "\U0001f98c", "a\u200bb", "ab"),
    *(
        "",
        " ",
        "\u3000",
        "\x1c",
        "\x1cLab2\x1f",
        "\u200b",
        "a\x00",
        "\x00",
        "\ud800",
        "%",
        "_",
        "'",
    ),
    *("x" * 100, "x" * 101, " " + "y" * 100 + " ", "\U0001f98c" * 100, "\U0001f98c" * 101),
    *("No Pool", "no pool", "<b>x</b>", "a\tb", "a\u0085", "\ufeffLab"),
]
_DESCRIPTIONS = [None, "", " ", "d", " d ", "x" * 2000, "x" * 2001, "a\x00", "\ud800", "\u4e2d\n"]


def _given() -> list[dict]:
    named = [{"name": name} for name in _NAMES]
    return named + [
        {"name": f"d{number}", "description": text} for number, text in enumerate(_DESCRIPTIONS)
    ]


def _run(service: str, code: str, asked) -> dict:
    env = {**os.environ, **_ENV, "DB_SCHEMA": ""}
    env.pop("VIRTUAL_ENV", None)
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=SERVICES_DIR / service,
        env=env,
        input=json.dumps(asked),
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, f"{service}: {result.stderr[-3000:]}"
    return json.loads(result.stdout.strip().splitlines()[-1])


@lru_cache(maxsize=1)
def _both() -> tuple[dict, dict]:
    """What ai-orchestrator plans of each request, and what inventory does with the body."""
    planned = _run("ai-orchestrator", _PLAN, {"given": _given()})
    bodies = [
        given if plan == "shape" else plan["body"]
        for given, plan in zip(_given(), planned["planned"], strict=True)
    ]
    return planned, _run("inventory", _STORE, bodies)


def test_both_services_hold_the_same_bounds_and_the_same_sentence():
    planned, stored = _both()
    for name in ("name", "description", "devices", "taken"):
        assert planned[name] == stored[name], name
    assert stored["schema_name"] == stored["name"]


def test_a_name_the_check_calls_free_is_created_as_planned_and_a_taken_one_refused():
    planned, stored = _both()
    seen = set()
    for given, plan, made in zip(_given(), planned["planned"], stored["created"], strict=True):
        if plan == "shape":
            # Inventory refuses what was sent as well.
            assert made == "shape", given
            seen.add("shape")
        elif plan["free"]:
            assert made != "shape" and made["status"] == 201, (given, made)
            answer = made["answer"]
            assert (answer["name"], answer["description"]) == (
                plan["body"]["name"],
                plan["body"]["description"],
            )
            assert answer["name"] == given["name"].strip()
            seen.add("free")
        else:
            assert made["status"] == 409, (given, made)
            seen.add("taken")
    assert seen == {"shape", "free", "taken"}


def test_inventorys_real_answers_read_as_what_they_are():
    """The create and the list name the group this person made, which may be filled; the bulk
    add and the detail say that the device is in it; and a group that holds a device by now is
    not filled any more."""
    _, stored = _both()
    real = stored["real"]
    for answer in ("created", "listed", "listed_later"):
        # SQLite gives a time back without its zone.
        real[answer] = {**real[answer], "created_at": f"{real[answer]['created_at']}Z"}
    read = _run("ai-orchestrator", _PLAN, real)
    assert read["fillable"] == [real["created"]["id"]] * 2
    assert (read["added"], read["inside"], read["later"]) == ("created", "created", None)
