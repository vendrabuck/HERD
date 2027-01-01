"""A proposed template beside inventory's own schema (AI-NEW-3, AI-NEW-4, issue #2622).

ai-orchestrator judges only the shape of what the model proposes; what a template may hold is
inventory's to say. So every structure inventory would take, in the parts the proposal has,
must be answered, and as it was given. Here both real judgments read the same generated
structures: inventory's `TemplateCreate` and ai-orchestrator's `read_proposal` with
`proposal_response`, each in a subprocess of its own, since both packages are named `app`.

What is compared: a structure the one takes the other answers, unchanged; the kinds of a
field; and that each part of the proposal is one of inventory's, by its name. What is not: a
structure inventory refuses may be answered (the rehearsal says why it cannot be), and two
things inventory's schema takes are refused on purpose, `required` as a text or a number
(`"yes"`, 1), which the tool calls a boolean, and a text with a lone surrogate, which no
answer can carry and no database stores. The generator makes neither.
"""

from __future__ import annotations

import json
import os
import random
import subprocess
import sys
from functools import lru_cache

from tests.unit.test_api_pages_wiring import _ENV, SERVICES_DIR

STRUCTURES = 3000

_INVENTORY = """
import json, sys, uuid
from typing import get_args
from pydantic import ValidationError
from app.schemas.template import FieldDefinition, SectionDefinition, TemplateCreate

def taken(given):
    try:
        made = TemplateCreate(driver_id=uuid.uuid4(), **given)
    except ValidationError:
        return None
    return json.loads(made.model_dump_json())

print(json.dumps({
    "kinds": get_args(FieldDefinition.model_fields["type"].annotation),
    "template": list(TemplateCreate.model_fields),
    "section": list(SectionDefinition.model_fields),
    "field": list(FieldDefinition.model_fields),
    "judged": [taken(given) for given in json.load(sys.stdin)],
}))
"""

_ORCHESTRATOR = """
import json, sys
from app.schemas.device_plan_proposal import proposal_response
from app.services.device_plan import KnownText, PlanRefused
from app.services.device_plan_proposal import (
    FieldAnswer, SectionAnswer, TemplateAnswer, TemplateProposal, read_proposal
)
from typing import get_args

def answered(given):
    try:
        read = read_proposal(given)
    except PlanRefused as exc:
        return exc.code
    proposal = TemplateProposal(read, KnownText(""), [])
    return json.loads(proposal_response(proposal).model_dump_json())

print(json.dumps({
    "kinds": get_args(FieldAnswer.model_fields["type"].annotation),
    "template": list(TemplateAnswer.model_fields),
    "section": list(SectionAnswer.model_fields),
    "field": list(FieldAnswer.model_fields),
    "judged": [answered(given) for given in json.load(sys.stdin)],
}))
"""

_WORDS = ["ip", "IP", "Rack 4", "password", "snmp_community", "a b", "é\u4e2d", "\U0001f98c"]
_ODD = ["", " ", "x\n", "nul\x00", "a\u200bb", "<b>", "x" * 255, "x" * 256, "user_id"]


def structures() -> list[dict]:
    """Templates of the proposal's parts, most of them such as inventory takes."""
    rng = random.Random(2622)

    def text() -> str:
        return rng.choice(_WORDS if rng.random() < 0.97 else _ODD)

    def field(number: int) -> dict:
        kind = rng.choice(["string", "number", "boolean", "dropdown", "password"])
        made = {"key": f"k{number}" if rng.random() < 0.97 else text(), "label": text()}
        made["label"] = rng.choice([made["label"], *_ODD])
        made["type"] = kind
        if rng.random() < 0.5:
            made["required"] = rng.random() < 0.5
        if kind == "dropdown" or rng.random() < 0.02:
            made["options"] = [text() for _ in range(rng.randrange(1, 4))]
        elif rng.random() < 0.5:
            made["options"] = None
        return made

    found = []
    for _ in range(STRUCTURES):
        count = rng.choice([0, 1, 2, 5, 60])
        sections = [{"name": text(), "fields": []} for _ in range(rng.randrange(1, 11))]
        for number in range(count):
            rng.choice(sections)["fields"].append(field(number))
        given = {"name": text(), "vendor": text(), "model": text(), "sections": sections}
        for part in ("part_number", "description"):
            if rng.random() < 0.7:
                given[part] = rng.choice([None, text()])
        found.append(given)
    return found


@lru_cache(maxsize=None)
def _asked(service: str, script: str) -> dict:
    env = {**os.environ, **_ENV}
    env.pop("VIRTUAL_ENV", None)
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=SERVICES_DIR / service,
        env=env,
        input=json.dumps(structures()),
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, f"{service}: {result.stderr[-3000:]}"
    return json.loads(result.stdout.strip().splitlines()[-1])


def _plain(template: dict) -> dict:
    """The proposal's parts of a template, from either side."""
    return {
        **{part: template[part] for part in ("name", "vendor", "model", "description")},
        "part_number": template["part_number"],
        "sections": [
            {
                "name": section["name"],
                "fields": [
                    {
                        **{part: field[part] for part in ("key", "label", "type", "required")},
                        "options": field["options"]
                        and [o["value"] if isinstance(o, dict) else o for o in field["options"]],
                    }
                    for field in section["fields"]
                ],
            }
            for section in template["sections"]
        ],
    }


def test_every_structure_inventory_takes_is_answered_as_it_was_given():
    inventory = _asked("inventory", _INVENTORY)["judged"]
    orchestrator = _asked("ai-orchestrator", _ORCHESTRATOR)["judged"]
    assert len(inventory) == len(orchestrator) == STRUCTURES
    taken = [pair for pair in zip(inventory, orchestrator) if pair[0] is not None]
    # The generator reaches both judgments of inventory, often.
    assert STRUCTURES * 0.3 < len(taken) < STRUCTURES * 0.95
    for stored, proposed in taken:
        assert isinstance(proposed, dict), (stored, proposed)
        assert _plain(proposed) == _plain(stored)


def test_the_parts_and_kinds_of_a_proposal_are_inventorys_own():
    inventory = _asked("inventory", _INVENTORY)
    orchestrator = _asked("ai-orchestrator", _ORCHESTRATOR)
    assert orchestrator["kinds"] == inventory["kinds"]
    assert set(orchestrator["template"]) - {"explanation"} < set(inventory["template"])
    assert orchestrator["section"] == inventory["section"]
    # Of a field the proposal has every part but the default.
    assert set(inventory["field"]) - set(orchestrator["field"]) == {"default"}
    assert set(orchestrator["field"]) < set(inventory["field"])
