"""The ONE depth bound for a caller's JSON object a service stores and answers back
(issue #1842), and the ONE walk that measures it.

A service that stores a caller's JSON object answers it back through a pydantic
response model, and pydantic-core refuses to serialize a value nested past 255
levels: the route answers 500, and when the value was stored first, every later read
of that row answers 500 too. So a request field that takes such an object refuses one
nested deeper than `JSON_OBJECT_MAX_DEPTH` levels, the object itself being level 1,
with one 422 item located at the field, of type `json_too_deep` and the fixed message
`JSON_TOO_DEEP_MESSAGE` (it names the bound and never the value). The bound is a
quarter of the serializer's limit, so the object still fits inside the response
models that carry it a few levels down.

Who uses it:

- inventory's `JsonObject` (a device's or port's `field_data`) and a device
  configuration version's `config` (INV-COL-7);
- user-profile's `JsonbObject` (`saved_filters`, `page_sizes`, `extras`, OPS-PREF-9);
- execution's recipe rule for a create's `field_data` (`FIELD_DATA_MAX_DEPTH`,
  DYN-RESULT-5), which equals this bound so the consumer refuses exactly what
  inventory would, and the validation report's bound one level deeper
  (`REPORT_MAX_DEPTH`, CFG-VAL-9), so a create output holding an accepted
  `field_data` fits the report.

A row stored before the bound existed may be deeper; the services that answer such
rows read them with `nested_deeper_than` and withhold the value (INV-DEV-19,
OPS-PREF-10). Cabling's canvas keeps its own bound of 64 levels (`MAX_CANVAS_DEPTH`),
judged in the same walk as the canvas's other shape rules.
"""

from __future__ import annotations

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
    it, and it stops at the first container past the limit."""
    pending: list[tuple[object, int]] = [(value, 1)]
    while pending:
        item, level = pending.pop()
        if isinstance(item, dict):
            children = item.values()
        elif isinstance(item, list):
            children = item
        else:
            continue
        if level > limit:
            return True
        pending.extend((child, level + 1) for child in children)
    return False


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
    object here: its fields are walked as fields of their own."""
    origin = typing.get_origin(annotation)
    args = typing.get_args(annotation)
    if origin is Annotated:
        guard = any(
            isinstance(item, AfterValidator) and item.func is refuse_too_deep
            for item in annotation.__metadata__
        )
        return _admits_object(args[0], bounded or guard)
    if origin in (typing.Union, types.UnionType) or (
        isinstance(origin, type) and issubclass(origin, (list, tuple, set, frozenset))
    ):
        found = [_admits_object(arg, bounded) for arg in args if arg is not Ellipsis]
        found = [item for item in found if item is not None]
        return all(found) if found else None
    if annotation in (dict, Mapping) or (isinstance(origin, type) and issubclass(origin, Mapping)):
        return bounded
    return None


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
