"""Hypervisor recipe result rules (ADR 0004, issue #937).

One home for how a create_instance or destroy_instance result is judged, so the
NATS consumer (which acts on it) and the package validator (which approves an
AI-drafted recipe before it ever runs) apply the SAME rule. A validator looser
than the consumer would pass a recipe that then fails every real provision.

A recipe is third-party code, so a value of the wrong shape in what one of its methods
returned or wrote is judged here too: a create's `field_data` that cannot be sent to
inventory (`field_data_problem`, issue #1835), and, for the package validation report,
an output or a transcript row that is not an object (`output_shape_problem`,
`transcript_object_rows`, issue #1836). Each is that method's failure, named by fixed
text with the JSON type or the key path, never the value.
"""

import json
import math
import re

from app.models.dynamic_instance import DynamicInstance
from app.services.driver_sandbox import storable_driver_value
from app.services.execution_service import driver_result_failed

# A character no UTF-8 text can carry: a surrogate code point (U+D800 to U+DFFF). A
# driver's JSON answer can hold one as an escape (`"\ud800"`), and the parent's
# `json.loads` turns it into one (issue #1835).
_SURROGATE = re.compile("[\ud800-\udfff]")

# What a refused `field_data` breaks, worded for the validation report (and so for the
# recipe-authoring repair prompt) after the problem `field_data_problem` names.
FIELD_DATA_RULE = (
    'create_instance must return "field_data" as an object (or leave it out) whose every '
    "key and string holds no surrogate code point and whose every number is finite: it is "
    "sent to inventory as UTF-8 JSON, which can carry neither; the execution consumer "
    "treats anything else as a failed create"
)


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


def field_data_problem(result: dict) -> str | None:
    """Why the `field_data` of a create_instance result cannot be sent to inventory, or
    None when it can (issue #1835).

    The consumer sends `field_data` to inventory's `POST /devices/internal` as UTF-8
    JSON with no NaN or Infinity (httpx's `json=` encoding), so a value it cannot
    encode never reaches inventory's own checks. Judged here, once, for the consumer
    and the package validator:

    - a falsy `field_data` (missing, null, false, 0, an empty string or array) is sent
      as an empty object, as it always was, and is no problem;
    - any other value that is not an object is refused (inventory would answer 422);
    - in an object, at any depth, a key or a string holding a surrogate code point
      (U+D800 to U+DFFF, which no UTF-8 text can carry) and a number that is not finite
      (NaN, Infinity, -Infinity) are refused.

    Nothing else is refused, so the rule is never stricter than inventory for a value
    the request can carry: a NUL character, any integer, and any nesting the parent
    could decode all pass here, and inventory judges them itself (a nesting too deep
    for the encoder, if one ever arrives, is the device create's backstop to refuse,
    `nats_consumer._create_dynamic_device`).

    The answer is fixed text naming the first problem in document order by the JSON
    type or the key path (`field_data["vm"]["disks"][0]`, each key as its JSON text,
    so a key's own NUL or surrogate is an escape), never the value. Iterative, so a
    value as deep as the JSON decoder allows never meets the recursion limit here.
    """
    output = result.get("output")
    if not isinstance(output, dict):
        return None
    field_data = output.get("field_data")
    if not field_data:
        return None
    if not isinstance(field_data, dict):
        return f"field_data is {json_type_name(field_data)}, not an object"
    # (value, path, is_key); a path is a chain of (parent path, key or index).
    pending: list[tuple[object, tuple | None, bool]] = [(field_data, None, False)]
    while pending:
        value, path, is_key = pending.pop()
        if isinstance(value, str):
            if _SURROGATE.search(value):
                where = f"the key {_field_data_path(path)}" if is_key else _field_data_path(path)
                return f"{where} holds a surrogate code point"
        elif isinstance(value, float):
            if not math.isfinite(value):
                return f"{_field_data_path(path)} is a number that is not finite (NaN or Infinity)"
        elif isinstance(value, dict):
            children: list[tuple[object, tuple | None, bool]] = []
            for key, item in value.items():
                child = (path, key)
                children.append((key, child, True))
                children.append((item, child, False))
            pending.extend(reversed(children))
        elif isinstance(value, list):
            pending.extend(
                (item, (path, index), False) for index, item in reversed(list(enumerate(value)))
            )
    return None


def _field_data_path(path: tuple | None) -> str:
    segments: list[str] = []
    while path is not None:
        path, segment = path
        segments.append(f"[{json.dumps(segment) if isinstance(segment, str) else segment}]")
    return "field_data" + "".join(reversed(segments))


def output_shape_problem(action: str, result: dict) -> str | None:
    """Why what driver method `action` returned cannot be reported as its output, or
    None when it can (issue #1836).

    Every driver method must return an object (docs/DRIVERS.md), and the validation
    report carries a step's output as an object or null. So an object, and no answer at
    all (output None: the call raised, failed in the sandbox, or the method returned
    None), pass; an array, a string, a number, or a boolean is the step's failure,
    named by its JSON type only.
    """
    output = result.get("output")
    if output is None or isinstance(output, dict):
        return None
    return f"{action} returned {json_type_name(output)}; a driver method must return an object"


def transcript_object_rows(action: str, result: dict) -> tuple[list[dict], str | None]:
    """The transcript rows of a driver call that are objects, and why the call fails
    when any row is not one (issue #1836), else None.

    A transcript row is an object (`driver_transcript.record_command` writes one), and
    the validation report carries each row as an object; a driver that writes its
    transcript file itself can write any JSON value on a line. Such a row is left out of
    the report and is the step's failure, named by its 1-based place among the rows and
    its JSON type only.
    """
    transcript = result.get("transcript") or []
    rows = [row for row in transcript if isinstance(row, dict)]
    if len(rows) == len(transcript):
        return rows, None
    first = next(i for i, row in enumerate(transcript) if not isinstance(row, dict))
    others = len(transcript) - len(rows) - 1
    more = f", and so {'is' if others == 1 else 'are'} {others} more" if others else ""
    return rows, (
        f"transcript row {first + 1} of {action} is {json_type_name(transcript[first])}, "
        f"not an object{more}; a transcript row must be an object, and rows that are not "
        "are left out of this report"
    )
