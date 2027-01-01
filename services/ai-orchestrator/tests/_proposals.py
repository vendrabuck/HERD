"""Answers of `propose_template`, honest and broken, made by a seeded generator.

The honest ones hold every part the tool has, with the odd texts a template may hold. The
broken ones are an honest one with a single fault put at every place it can stand in, so a
test that takes one of them knows which fault was let through and where.
"""

from __future__ import annotations

import copy
import random
from collections.abc import Iterator
from typing import Any, get_args

from app.services.device_plan_proposal import FieldAnswer, FieldKind, SectionAnswer, TemplateAnswer

KINDS = get_args(FieldKind)
TEXTS = [
    *("Arista", "7050SX3-48YC8", "ip", "HERD_ip_address", "Rack 4", "user_id", "IP", "Ip"),
    *("", " ", " edge ", "line\nbreak", "tab\there", "nul\x00", "a\u200bb", "\u0440assword"),
    *("<img src=x onerror=confirm()>", "é\u4e2d\U0001f98c", "__proto__", "x" * 5000),
    *("password", "Enable Password", "SNMP community", "API Keys", "loginPw", "Pinout", "Compass"),
]
# Every name the issue lists, and more a model could bring.
FORBIDDEN = [
    *("default", "driver", "secret", "driver_id", "driver_name", "group", "groups", "exclusive"),
    *("icon", "is_secret", "not_secret", "default_value", "value", "template_type", "devices"),
    *("hypervisor_id", "poll_interval_seconds", "confirm", "devicegroup", ""),
]
LOOK_ALIKE = str.maketrans({"a": "\u0430", "e": "\u0435", "o": "\u043e", "p": "\u0440"})
VALUES = [None, False, True, 0, "x", [], {}]


def honest(rng: random.Random, sections: int = 3, fields: int = 4) -> dict[str, Any]:
    def text() -> str:
        return rng.choice(TEXTS)

    def field() -> dict[str, Any]:
        made: dict[str, Any] = {"key": text(), "label": text(), "type": rng.choice(KINDS)}
        # What a model may leave out is there, null, or given.
        if rng.random() < 0.7:
            made["required"] = rng.random() < 0.5
        if rng.random() < 0.7:
            choices = [text() for _ in range(rng.randrange(4))]
            made["options"] = None if rng.random() < 0.5 else choices
        return made

    answer: dict[str, Any] = {
        key: rng.choice([None, text()])
        for key in ("name", "vendor", "model", "part_number", "description")
        if rng.random() < 0.9
    }
    answer["sections"] = [
        {"name": text(), "fields": [field() for _ in range(rng.randrange(fields + 1))]}
        for _ in range(rng.randrange(sections + 1))
    ]
    if rng.random() < 0.9:
        answer["explanation"] = text()
    return answer


def full() -> dict[str, Any]:
    """One answer with every part given, for the faults to stand in."""
    field = {"key": "speed", "label": "Speed", "type": "dropdown", "required": True}
    return {
        **dict.fromkeys(("name", "vendor", "model", "part_number", "description"), "x"),
        "sections": [
            {"name": "A", "fields": [{**field, "options": ["1G", "10G"]}]},
            {"name": "B", "fields": [{**field, "options": None}, {**field, "options": []}]},
        ],
        "explanation": "x",
    }


def _objects(answer: dict[str, Any]) -> Iterator[tuple[str, dict[str, Any], list[str]]]:
    """Every object of the answer: where it is, itself, and the keys it may have."""
    yield "template", answer, list(TemplateAnswer.model_fields)
    for s, section in enumerate(answer["sections"]):
        yield f"section {s}", section, list(SectionAnswer.model_fields)
        for f, field in enumerate(section["fields"]):
            yield f"field {s}.{f}", field, list(FieldAnswer.model_fields)


def _near(key: str) -> list[str]:
    """Names that are not `key` and look like it."""
    forms = {
        key.upper(),
        key.title(),
        f" {key}",
        f"{key} ",
        f"{key}\u200b",
        key.translate(LOOK_ALIKE),
    }
    return sorted(forms - {key})


def with_an_extra_key() -> Iterator[tuple[str, Any]]:
    """One key the tool does not have, at every depth, with every kind of value."""
    places = [where for where, _object, _keys in _objects(full())]
    for number, where in enumerate(places):
        _where, _object, allowed = list(_objects(full()))[number]
        names = [*FORBIDDEN, *(near for key in (*allowed, *FORBIDDEN) for near in _near(key))]
        # The key of another depth is no key here (`options` of the template).
        names += [key for _w, _o, keys in _objects(full()) for key in keys if key not in allowed]
        for name in sorted({*names} - {*allowed}):
            for value in VALUES if name in FORBIDDEN else ["x"]:
                answer = full()
                list(_objects(answer))[number][1][name] = value
                yield f"{where}: {name!r} = {value!r}", answer


_WRONG = [None, True, 0, 1.5, "x", [], ["x"], [["x"]], {}, {"x": "x"}, float("nan")]
# One part of a list of another type.
_WRONG += [["x", None], ["x", 1]]
_RIGHT = {
    "a text or null": lambda v: v is None or isinstance(v, str),
    "a text": lambda v: isinstance(v, str),
    "a yes or no": lambda v: isinstance(v, bool),
    "a kind": lambda v: isinstance(v, str) and v in KINDS,
    "texts or null": lambda v: (
        v is None or (isinstance(v, list) and all(type(x) is str for x in v))
    ),
    "objects": lambda v: v == [],
}
_SHAPES = {
    "template": dict.fromkeys(
        ("name", "vendor", "model", "part_number", "description"), "a text or null"
    )
    | {"sections": "objects", "explanation": "a text"},
    "section": {"name": "a text", "fields": "objects"},
    "field": {"key": "a text", "label": "a text", "type": "a kind", "required": "a yes or no"}
    | {"options": "texts or null"},
}


def with_a_wrong_type() -> Iterator[tuple[str, Any]]:
    """Each place given each kind of value it may not hold, and each needed key left out."""
    for value in _WRONG:
        yield f"answer = {value!r}", value
    for number, (where, _object, allowed) in enumerate(_objects(full())):
        shape = _SHAPES[where.split()[0]]
        assert sorted(shape) == sorted(allowed)
        for key, right in shape.items():
            for value in _WRONG:
                if not _RIGHT[right](value):
                    answer = full()
                    list(_objects(answer))[number][1][key] = value
                    yield f"{where}: {key} = {value!r}", answer
        for key in {"template": ["sections"], "section": ["name", "fields"]}.get(
            where.split()[0], ["key", "label", "type"]
        ):
            answer = full()
            del list(_objects(answer))[number][1][key]
            yield f"{where}: no {key}", answer


def of_size(sections: int, fields: int) -> dict[str, Any]:
    """An answer of so many sections that hold so many fields together."""
    field = {"key": "k", "label": "l", "type": "string"}
    made = [{"name": f"s{n}", "fields": []} for n in range(sections)]
    for number in range(fields):
        made[number % sections]["fields"].append({**field, "key": f"k{number}"})
    return {"name": "x", "sections": made, "explanation": ""}


def as_answered(answer: dict[str, Any]) -> dict[str, Any]:
    """What the route has to answer of an honest answer, but for what the service adds."""
    told = {
        key: answer.get(key) for key in ("name", "vendor", "model", "part_number", "description")
    }
    told["sections"] = copy.deepcopy(answer["sections"])
    for section in told["sections"]:
        for field in section["fields"]:
            field.setdefault("required", False)
            field.setdefault("options", None)
    return told


def without_additions(proposal: dict[str, Any]) -> dict[str, Any]:
    """A proposal without the marks, the questions answered beforehand, and the rest the
    service adds: what the model gave."""
    given = {
        key: value
        for key, value in copy.deepcopy(proposal).items()
        if key not in ("marks", "explanation", "masked_lines")
    }
    for section in given["sections"]:
        for field in section["fields"]:
            del field["secret"]
            if field["options"] is not None:
                field["options"] = [choice["value"] for choice in field["options"]]
    return given
