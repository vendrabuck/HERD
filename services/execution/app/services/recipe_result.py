"""Hypervisor recipe result rules (ADR 0004, issue #937).

One home for how a create_instance or destroy_instance result is judged, so the
NATS consumer (which acts on it) and the package validator (which approves an
AI-drafted recipe before it ever runs) apply the SAME rule. A validator looser
than the consumer would pass a recipe that then fails every real provision.

A recipe is third-party code, so a value of the wrong shape in what one of its methods
returned or wrote is judged here too: a create's `field_data` that cannot be sent to
inventory (`field_data_problem`, issue #1835), and, for the package validation report,
an output or a transcript row that is not an object or is nested deeper than
REPORT_MAX_DEPTH (`output_shape_problem`, `transcript_object_rows`, issue #1836). Each
is that method's failure, named by fixed text with the JSON type or the key path, never
the value.
"""

import json
import math
import re

from herd_common.json_depth import JSON_OBJECT_MAX_DEPTH, nested_deeper_than

from app.models.dynamic_instance import DynamicInstance
from app.services.driver_sandbox import storable_driver_value
from app.services.execution_service import driver_result_failed
from app.services.wiring.upstream import PermanentEventError

# A character no UTF-8 text can carry: a surrogate code point (U+D800 to U+DFFF). A
# driver's JSON answer can hold one as an escape (`"\ud800"`), and the parent's
# `json.loads` turns it into one (issue #1835).
_SURROGATE = re.compile("[\ud800-\udfff]")

# How deep a create's `field_data` may nest (the object itself is level 1): inventory's
# own bound for a `field_data` it stores, `herd_common.json_depth.JSON_OBJECT_MAX_DEPTH`
# (INV-COL-7, issue #1842), so the consumer refuses exactly the values inventory's
# request model refuses for their depth, on the first delivery (issue #1835).
FIELD_DATA_MAX_DEPTH = JSON_OBJECT_MAX_DEPTH

# How deep a driver-produced value the package validation report carries: an output,
# a transcript row, or a config schema whose objects and arrays nest deeper than this
# (the value itself is level 1) is the step's failure and is left out of the report.
# The report's model serializes its `dict` fields with pydantic-core, which refuses
# past 255 levels and answers 500 (measured through the real route: an output, a
# transcript row, or a schema 255 levels deep answers 200, one 256 deep answers 500),
# so 64 leaves that limit four times over (CFG-VAL-9, issue #1836). One over
# FIELD_DATA_MAX_DEPTH, so a create output holding an accepted field_data always fits
# the report.
REPORT_MAX_DEPTH = FIELD_DATA_MAX_DEPTH + 1

# A key path in a problem text names each key by at most this many characters of it
# (then `...`), and at most this many segments at each end of the path (with `...`
# between), so the text stays short whatever the value holds.
_PATH_KEY_CHARACTERS = 64
_PATH_END_SEGMENTS = 8

# What a refused `field_data` breaks, worded for the validation report (and so for the
# recipe-authoring repair prompt) after the problem `field_data_problem` names.
FIELD_DATA_RULE = (
    'create_instance must return "field_data" as an object, or leave it out or return a '
    'falsy value (null, false, 0, "", or []), which is sent as an empty object; in the '
    f"object, nesting may go at most {FIELD_DATA_MAX_DEPTH} levels deep, no key or string "
    "may hold a surrogate code point, and every number must be finite: it is sent to "
    "inventory as UTF-8 JSON, which can carry neither a surrogate nor a number that is not "
    "finite, and inventory refuses a deeper one; the execution consumer treats anything "
    "else as a failed create"
)


class RecipeResultRefused(PermanentEventError):
    """A recipe create_instance result the consumer refuses for its shape: a success
    without a usable instance_ref (DYN-CREATE-19) or a field_data that cannot be sent
    (DYN-CREATE-31). Permanent, so the event is dead-lettered on its first delivery, and
    a class of its own, so the stored failure reason (`provisioning failed:
    RecipeResultRefused`, class name only) names the problem's kind."""


def recipe_reported_success(result: dict) -> bool:
    """True when both the sandbox ran and the recipe's own success flag is set.

    Built on the shared ``driver_result_failed`` rule with one STRICTER delta:
    create_instance and destroy_instance must positively acknowledge with
    {"success": True, ...}, so a missing ``success`` key counts as failure
    here, where ``driver_result_failed``'s bare-data posture counts it as
    success. The delta is deliberate; do not swap one helper for the other
    (a recipe that never acknowledges an instance create must not be treated
    as provisioned). Login and logout are judged by
    ``recipe_session_succeeded`` instead.
    """
    failed, _ = driver_result_failed(result)
    if failed:
        return False
    output = result.get("output")
    return isinstance(output, dict) and bool(output.get("success"))


def recipe_session_succeeded(result: dict) -> bool:
    """True when a recipe ``login`` or ``logout`` call succeeded (issue #1027).

    The physical drivers' rule, ``driver_result_failed``, unchanged: the sandbox
    call must have completed, and a PRESENT ``success`` key in the returned
    object must be truthy, so ``{"success": false}`` returned without raising
    is a failed login. A missing key stays success (a bare-data return), the
    posture the package validator has always applied to login and logout, so a
    recipe that validates green is never refused here on a missing key. Unlike
    create_instance and destroy_instance there is no instance to prove, so the
    stricter missing-key rule of ``recipe_reported_success`` does not apply.
    """
    failed, _ = driver_result_failed(result)
    return not failed


def created_instance_ref(result: dict) -> str | None:
    """The instance_ref a successful create_instance returned, or None.

    instance_ref is a required key of create_instance's result (docs/DRIVERS.md):
    it is the only handle a teardown can destroy by. A create that reports
    success with no instance_ref, an empty one, or a non-string one is treated
    as a failed create (issue #937): the consumer leaves the ledger row CREATING
    for a keyed teardown, and the package validator fails the draft, instead of
    an ACTIVE row carrying a live instance nothing can address. So is a ref that
    `dynamic_instances.instance_ref` (a `String(255)`) cannot store as it is: one
    holding a NUL character (issue #1764), one holding a surrogate code point, or
    one longer than 255 characters (issue #1804). A ref is an identity, so it is
    never rewritten or cut the way a transcript line is: it is accepted only when
    `driver_sandbox.storable_driver_value` returns it unchanged.
    """
    output = result.get("output")
    if not isinstance(output, dict):
        return None
    ref = output.get("instance_ref")
    if (
        isinstance(ref, str)
        and ref.strip()
        and storable_driver_value(ref, DynamicInstance.instance_ref) == ref
    ):
        return ref
    return None


def json_type_name(value: object) -> str:
    """The JSON type of `value`, which a driver produced, with its article: "an
    object", "an array", "a string", "a number", "a boolean", or "null". A report names
    a value of the wrong shape by this alone, never by its text. Any other Python type
    (none comes out of a JSON answer) is named by its class."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "a boolean"
    if isinstance(value, (int, float)):
        return "a number"
    if isinstance(value, str):
        return "a string"
    if isinstance(value, list):
        return "an array"
    if isinstance(value, dict):
        return "an object"
    return f"a {type(value).__name__}"


class FieldDataProblem(str):
    """Why a create's `field_data` cannot be sent: as a text, the report's own sentence,
    which names the key path. `told` is the same problem for a log line and for an
    exception's message: a key or a value, and what is wrong with it, with no key
    (CFG-SBX-13)."""

    told: str

    def __new__(cls, where: str, what: str, *, told: str):
        problem = super().__new__(cls, f"{where} {what}")
        problem.told = f"{told} {what}"
        return problem


def field_data_problem(result: dict) -> FieldDataProblem | None:
    """Why the `field_data` of a create_instance result cannot be sent to inventory, or
    None when it can (issue #1835).

    The consumer sends `field_data` to inventory's `POST /devices/internal` as UTF-8
    JSON with no NaN or Infinity (httpx's `json=` encoding), so a value it cannot
    encode never reaches inventory's own checks. Judged here, once, for the consumer
    and the package validator:

    - a falsy `field_data` (a missing key, null, false, 0, an empty string, an empty
      array, or an empty object) is sent as an empty object, as it always was, and is
      no problem;
    - any other value that is not an object is refused (inventory would answer 422);
    - in an object, at any depth, a key or a string holding a surrogate code point
      (U+D800 to U+DFFF, which no UTF-8 text can carry) and a number that is not finite
      (NaN, Infinity, -Infinity) are refused;
    - so is an object or array nested deeper than FIELD_DATA_MAX_DEPTH levels (the
      field_data object itself is level 1), the bound inventory's request model refuses
      past with 422 (INV-COL-7), which the consumer would otherwise learn only after
      the recipe's create ran.

    Nothing else is refused: a NUL character and any integer pass here, and inventory
    judges them itself.

    The answer is fixed text naming the first problem in document order by the JSON
    type or the key path (`field_data["vm"]["disks"][0]`, each key as its JSON text,
    so a key's own NUL or surrogate is an escape), never the value; the path is cut as
    `_field_data_path` says. Its `told` names no key. Iterative, so a value as deep as the
    JSON decoder allows never meets the recursion limit here. It measures depth in this walk
    rather than with `herd_common.json_depth.nested_deeper_than`, by decision: the problems
    of every kind are judged in one pass in document order, and the depth problem names the
    path of the first container past the bound (docs/specs/CONVENTIONS.md).
    """
    output = result.get("output")
    if not isinstance(output, dict):
        return None
    field_data = output.get("field_data")
    if not field_data:
        return None
    if not isinstance(field_data, dict):
        what = f"is {json_type_name(field_data)}, not an object"
        return FieldDataProblem("field_data", what, told="field_data")
    # (value, path, is_key, level); a path is a chain of (parent path, key or index),
    # and the level is the nesting level a container there would have.
    pending: list[tuple[object, tuple | None, bool, int]] = [(field_data, None, False, 1)]
    while pending:
        value, path, is_key, level = pending.pop()
        if isinstance(value, (dict, list)) and level > FIELD_DATA_MAX_DEPTH:
            what = f"is nested deeper than {FIELD_DATA_MAX_DEPTH} levels"
            return FieldDataProblem(_field_data_path(path), what, told="a value in field_data")
        if isinstance(value, str):
            if _SURROGATE.search(value):
                where = f"the key {_field_data_path(path)}" if is_key else _field_data_path(path)
                told = "a key in field_data" if is_key else "a value in field_data"
                return FieldDataProblem(where, "holds a surrogate code point", told=told)
        elif isinstance(value, float):
            if not math.isfinite(value):
                what = "is a number that is not finite (NaN or Infinity)"
                return FieldDataProblem(_field_data_path(path), what, told="a value in field_data")
        elif isinstance(value, dict):
            children: list[tuple[object, tuple | None, bool, int]] = []
            for key, item in value.items():
                child = (path, key)
                children.append((key, child, True, level + 1))
                children.append((item, child, False, level + 1))
            pending.extend(reversed(children))
        elif isinstance(value, list):
            pending.extend(
                (item, (path, index), False, level + 1)
                for index, item in reversed(list(enumerate(value)))
            )
    return None


def _field_data_path(path: tuple | None) -> str:
    """`field_data` followed by one `[...]` segment per key or index on `path`. A key is
    written as the JSON text of its first `_PATH_KEY_CHARACTERS` characters, followed by
    `...` when it is longer; a path of more than twice `_PATH_END_SEGMENTS` segments
    keeps that many at each end with `...` between. So the text is short whatever the
    value holds (issue #1835 review: a 1 MB key used to make a 1 MB problem)."""
    segments: list[str] = []
    while path is not None:
        path, segment = path
        if isinstance(segment, str):
            text = json.dumps(segment[:_PATH_KEY_CHARACTERS])
            if len(segment) > _PATH_KEY_CHARACTERS:
                text += "..."
            segments.append(f"[{text}]")
        else:
            segments.append(f"[{segment}]")
    segments.reverse()
    if len(segments) > 2 * _PATH_END_SEGMENTS:
        segments = [
            *segments[:_PATH_END_SEGMENTS],
            "...",
            *segments[-_PATH_END_SEGMENTS:],
        ]
    return "field_data" + "".join(segments)


def output_shape_problem(action: str, result: dict) -> str | None:
    """Why what driver method `action` returned cannot be reported as its output, or
    None when it can (issue #1836).

    Every driver method must return an object (docs/DRIVERS.md), and the validation
    report carries a step's output as an object or null, nested at most
    REPORT_MAX_DEPTH levels deep. So an object within that depth, and no answer at all
    (output None: the call raised, failed in the sandbox, or the method returned None),
    pass; an array, a string, a number, or a boolean is the step's failure, named by its
    JSON type only, and so is an object nested deeper (issue #1836 review).
    """
    output = result.get("output")
    if output is None:
        return None
    if not isinstance(output, dict):
        return f"{action} returned {json_type_name(output)}; a driver method must return an object"
    if nested_deeper_than(output, REPORT_MAX_DEPTH):
        return (
            f"{action} returned a value nested deeper than {REPORT_MAX_DEPTH} levels; a "
            f"driver method must return an object nested at most {REPORT_MAX_DEPTH} levels "
            "deep"
        )
    return None


def _row_problem(row: object) -> str | None:
    if not isinstance(row, dict):
        return f"{json_type_name(row)}, not an object"
    if nested_deeper_than(row, REPORT_MAX_DEPTH):
        return f"an object nested deeper than {REPORT_MAX_DEPTH} levels"
    return None


def transcript_object_rows(action: str, result: dict) -> tuple[list[dict], str | None]:
    """The transcript rows of a driver call that the validation report can carry, and
    why the call fails when any row is left out (issue #1836), else None.

    A transcript row is an object (`driver_transcript.record_command` writes one), and
    the validation report carries each row as an object nested at most REPORT_MAX_DEPTH
    levels deep; a driver that writes its transcript file itself can write any JSON
    value on a line. A row that is not an object, or is nested deeper, is left out of
    the report and is the step's failure, named by its 1-based place among the rows and
    its JSON type only; the rest of them are counted.
    """
    transcript = result.get("transcript") or []
    problems = [_row_problem(row) for row in transcript]
    rows = [row for row, problem in zip(transcript, problems) if problem is None]
    if len(rows) == len(transcript):
        return rows, None
    first = next(i for i, problem in enumerate(problems) if problem is not None)
    others = len(transcript) - len(rows) - 1
    more = (
        f", and {others} more {'row' if others == 1 else 'rows'} cannot be reported"
        if others
        else ""
    )
    return rows, (
        f"transcript row {first + 1} of {action} is {problems[first]}{more}; a transcript "
        f"row must be an object nested at most {REPORT_MAX_DEPTH} levels deep, and rows "
        "that are not are left out of this report"
    )
