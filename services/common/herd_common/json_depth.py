"""The ONE depth bound for a caller's JSON object a service stores and answers back
(issue #1842), the ONE walk that measures it, and the ONE read rule for a stored
object deeper than the bound.

A service that stores a caller's JSON object answers it back through a pydantic
response model, and pydantic-core refuses to serialize a value nested past 255
levels: the route answers 500, and when the value was stored first, every later read
of that row answers 500 too. So a request field that takes such an object refuses one
nested deeper than `JSON_OBJECT_MAX_DEPTH` levels, the object itself being level 1,
with one 422 item located at the field, of type `json_too_deep` and the fixed message
`JSON_TOO_DEEP_MESSAGE` (it names the bound and never the value). The bound is about
a quarter of the serializer's limit, so the object still fits inside the response
models that carry it a few levels down; `services/common/tests/test_json_depth.py`
fails when a pydantic upgrade leaves less than three times the bound.

Who uses it:

- inventory's `JsonObject` (a device's or port's `field_data`) and a device
  configuration version's `config` (INV-COL-7);
- execution's `ManualExecuteRequest.method_kwargs`, the arguments an execute hands a
  driver, which inventory's apply paths fill with that `config` (CFG-EXEC-18);
- user-profile's `JsonbObject` (`saved_filters`, `page_sizes`, `extras`, OPS-PREF-9);
- execution's recipe rule for a create's `field_data` (`FIELD_DATA_MAX_DEPTH`,
  DYN-RESULT-5), which equals this bound so the consumer refuses exactly what
  inventory would, and the validation report's bound one level deeper
  (`REPORT_MAX_DEPTH`, CFG-VAL-9), so a create output holding an accepted
  `field_data` fits the report. The report's own checks measure depth with
  `nested_deeper_than`; `field_data_problem` keeps a walk of its own, by decision,
  since it names the first problem of three kinds (depth, a surrogate, a number that
  is not finite) in document order by key path, which a yes-or-no walk cannot;
- execution's driver config schema capture and its one read, at the report's bound
  (`driver_loader.CONFIG_SCHEMA_MAX_DEPTH`, CFG-SCHEMA-14), measured with
  `nested_deeper_than`: a deeper schema is stored, and a stored one read, as none;
- ai-orchestrator, for model output rather than a caller's: an assistant tool call
  with an argument nested deeper is refused at dispatch, before any handler runs, and
  kept with a placeholder input (AI-TOOL-14), and a deeper topology proposal is no
  usable answer (AI-GEN-17).

A row stored before the bound existed may be deeper. Inventory's device and port
answers, execution's run answers, reservations' answers of a purpose suggestion, and
user-profile's preferences answers read a stored object through `answerable_object`,
which leaves out only the top-level keys whose values make it too deep (INV-DEV-19,
INV-PORT-12, CFG-RUN-9, RES-PURPOSE-17, OPS-PREF-10); the first four through
`answer_stored_object`, which also logs the one warning naming the row.
Inventory's device export leaves such a device out of the file whole, never with keys
left out (INV-BULK-29). Inventory's configuration version reads, diff, and restore
refuse a stored `config` deeper than the bound with a fixed 409 instead (CFG-VER-3).
Cabling's
canvas keeps its own bound of 64 levels (`MAX_CANVAS_DEPTH`), judged in the same walk
as the canvas's other shape rules.
"""

from __future__ import annotations

import dataclasses
import logging
import types
import typing
from collections.abc import Mapping
from typing import Annotated, Any

from pydantic import AfterValidator, BaseModel
from pydantic.fields import FieldInfo
from pydantic_core import PydanticCustomError

# How deep a caller's JSON object a service stores may nest, the object itself being
# level 1 (a string, a number, a boolean, or null inside it adds no level).
JSON_OBJECT_MAX_DEPTH = 63

JSON_TOO_DEEP_TYPE = "json_too_deep"
JSON_TOO_DEEP_MESSAGE = f"Value is nested deeper than {JSON_OBJECT_MAX_DEPTH} levels"


def nested_deeper_than(value: object, limit: int) -> bool:
    """Whether `value`'s objects and arrays nest deeper than `limit` levels, `value`
    itself being level 1 when it is one (a string or a number is level 0). Iterative, so
    a value nested past the interpreter's recursion limit is measured without meeting
    it; only objects and arrays are put on its stack, and it stops at the first one
    past the limit."""
    if not isinstance(value, dict | list):
        return False
    pending: list[tuple[dict | list, int]] = [(value, 1)]
    while pending:
        item, level = pending.pop()
        if level > limit:
            return True
        children = item.values() if isinstance(item, dict) else item
        pending.extend((child, level + 1) for child in children if isinstance(child, dict | list))
    return False


def answerable_object(value: Any) -> tuple[Any, int]:
    """What a route answers for a stored JSON object, and how many of its top-level
    keys it leaves out (the read rule of INV-DEV-19 and OPS-PREF-10).

    An object nested at most `JSON_OBJECT_MAX_DEPTH` levels deep is returned as it is
    (the same object, not a copy) with 0. A deeper one is returned as a new object
    holding every top-level key whose value is kept, in the stored order: a key's value
    is kept exactly when the object holding only that key nests at most the bound, so
    only the keys whose values make the object too deep are left out, and the count of
    those is returned. A value that is not an object (no route stores one, but a
    stored `json` value can be anything) is returned as it is when within the bound,
    and as `{}` with a count of 1 when deeper. `value` itself is never changed. The
    count, not the key names, is returned so no caller can log a stored key by
    accident."""
    if not nested_deeper_than(value, JSON_OBJECT_MAX_DEPTH):
        return value, 0
    if not isinstance(value, dict):
        return {}, 1
    kept = {
        key: item
        for key, item in value.items()
        if not nested_deeper_than({key: item}, JSON_OBJECT_MAX_DEPTH)
    }
    return kept, len(value) - len(kept)


def answer_stored_object(
    value: Any, *, logger: logging.Logger, row: str, extra: dict[str, str]
) -> tuple[Any, bool]:
    """What a route answers for a row's stored JSON object, and whether it left keys
    out: `answerable_object(value)`, plus, when it left any out, one WARNING
    `<row> nested deeper than 63 levels; answered without the keys that nest past it`
    on `logger` with `extra` (an `action` and the row's ids). `row` names the row and
    the object (`Device <id> has a stored field_data`) and `extra` holds ids only, so
    nothing of the value reaches the log. Inventory's device and port answers,
    execution's run answers, and reservations' answers of a purpose suggestion read a
    stored object through it (INV-DEV-19, INV-PORT-12, CFG-RUN-9, RES-PURPOSE-17), and
    a new read that answers a stored object with keys left out uses it;
    user-profile's preferences answers call `answerable_object` and log their own
    warning (OPS-PREF-10)."""
    answered, left_out = answerable_object(value)
    if left_out:
        logger.warning(
            "%s nested deeper than %d levels; answered without the keys that nest past it",
            row,
            JSON_OBJECT_MAX_DEPTH,
            extra=extra,
        )
    return answered, left_out > 0


def refuse_too_deep(value: Any) -> Any:
    """Return `value`, or raise the `json_too_deep` error when it nests deeper than
    `JSON_OBJECT_MAX_DEPTH` levels. The validator for a request field holding a JSON
    object a service stores (`AfterValidator(refuse_too_deep)`)."""
    if nested_deeper_than(value, JSON_OBJECT_MAX_DEPTH):
        raise PydanticCustomError(JSON_TOO_DEEP_TYPE, JSON_TOO_DEEP_MESSAGE)
    return value


def json_too_deep_refusal(*loc: str | int) -> dict[str, Any]:
    """The body of the 422 a depth refusal at `loc` answers, through the ONE validation
    handler (each item exactly `{type, loc, msg}`): what a test compares a response's
    JSON with."""
    return {
        "detail": [{"type": JSON_TOO_DEEP_TYPE, "loc": list(loc), "msg": JSON_TOO_DEEP_MESSAGE}]
    }


def _admits_object(annotation: Any, bounded: bool) -> bool | None:
    """Whether `annotation` admits a JSON object (a dict, or an element of a list,
    tuple, or set that is one) not guarded by `refuse_too_deep`: None when it admits
    none, else whether every object it admits is guarded. `bounded` says an
    `AfterValidator(refuse_too_deep)` sits on an `Annotated` above it. A model is no
    object here: its fields are walked as fields of their own. `Any`, `object`, a bare
    `list`, `tuple`, `set`, or `frozenset` (whose items are `Any`), a TypedDict, and a
    dataclass (a pydantic dataclass included, whose fields this walk does not follow)
    admit an object too, so each is reported unguarded unless the bound sits above it
    (fail closed)."""
    origin = typing.get_origin(annotation)
    args = typing.get_args(annotation)
    if origin is Annotated:
        guard = any(
            isinstance(item, AfterValidator) and item.func is refuse_too_deep
            for item in annotation.__metadata__
        )
        return _admits_object(args[0], bounded or guard)
    if annotation in (Any, object) or annotation in _BARE_SEQUENCES:
        return bounded
    if typing.is_typeddict(annotation) or (
        isinstance(annotation, type) and dataclasses.is_dataclass(annotation)
    ):
        return bounded
    if origin in (typing.Union, types.UnionType) or (
        isinstance(origin, type) and issubclass(origin, (list, tuple, set, frozenset))
    ):
        found = [_admits_object(arg, bounded) for arg in args if arg is not Ellipsis]
        found = [item for item in found if item is not None]
        return all(found) if found else None
    if annotation in (dict, Mapping) or (isinstance(origin, type) and issubclass(origin, Mapping)):
        return bounded
    return None


# A sequence annotation with no item type: its items are `Any`.
_BARE_SEQUENCES = (list, tuple, set, frozenset)


def _field_annotation(field: FieldInfo) -> Any:
    if field.metadata:
        return Annotated[(field.annotation, *field.metadata)]
    return field.annotation


def _models_in(annotation: Any) -> list[type[BaseModel]]:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return [annotation]
    return [model for arg in typing.get_args(annotation) for model in _models_in(arg)]


def request_object_fields(app: Any) -> dict[str, bool]:
    """Every field of `app`'s request body models that admits a JSON object, by
    `<Model>.<field>`, with whether `refuse_too_deep` guards every object it admits
    (an `AfterValidator(refuse_too_deep)` on an `Annotated` around it, the field's own
    metadata included). The walk starts at each route's body parameters, through every
    dependency, and follows the models their fields hold. A body parameter that is
    itself a dict, and a body a route reads by hand, are not walked; a validator in a
    `field_validator`, a `model_validator`, or any other validator class does not
    count. Each service's test names the fields it expects, so the walk cannot pass by
    finding none."""
    from fastapi.routing import APIRoute, iter_route_contexts

    pending: list[type[BaseModel]] = []
    # The walk `column_text.request_text_fields` takes: an included router's routes too.
    for context in iter_route_contexts(app.routes):
        route = context.original_route
        if not isinstance(route, APIRoute):
            continue
        stack = [route.dependant]
        while stack:
            dependant = stack.pop()
            stack.extend(dependant.dependencies)
            for param in dependant.body_params:
                pending.extend(_models_in(_field_annotation(param.field_info)))
    found: dict[str, bool] = {}
    seen: set[type] = set()
    while pending:
        model = pending.pop()
        if model in seen:
            continue
        seen.add(model)
        for name, field in model.model_fields.items():
            annotation = _field_annotation(field)
            guarded = _admits_object(annotation, False)
            if guarded is not None:
                found[f"{model.__name__}.{name}"] = guarded
            pending.extend(_models_in(annotation))
    return found
