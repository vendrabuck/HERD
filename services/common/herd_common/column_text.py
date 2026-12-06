"""The ONE refusal of a NUL character in request text bound for PostgreSQL (#1764).

PostgreSQL refuses a NUL character (U+0000) in a bound `text` or `varchar` value
(SQLSTATE 22021, `CharacterNotInRepertoireError` under asyncpg) and in a `jsonb` value
(SQLSTATE 22P05, `UntranslatableCharacterError`), so a request string that a route
writes to such a column, or compares with one, holding a NUL fails at the statement
and answers 500. SQLite stores a NUL like any other character, so the unit suites
never see it. A request schema therefore refuses the NUL before any database work, as
one 422 item located at the field, of type `text_holds_nul` with the message
`NUL_TEXT_MESSAGE`:

- `ColumnText`: a string written to (or compared with) a text column. Compose it with
  a `Field(...)` for the length, as `ColumnText | None = Field(default=None,
  max_length=2000)`; the shape of the generated JSON schema does not change. A
  required query or form parameter is written `Annotated[ColumnText, Query()]`:
  FastAPI drops the validator of `name: ColumnText = Query()`.
- `refuse_nul_deep`: the validator for a value written to a `jsonb` column (a dict or
  list of any depth); it refuses a NUL in any string it holds, keys included. A `json`
  column stores a NUL escape, so it needs no refusal.

`request_text_fields(app)` walks every route's request bodies, query parameters, and
path parameters and returns each string leaf, with whether one of these refusals
guards it; each service's `test_request_text_nul.py` holds the classification of its
leaves as data and fails, through `classification_problems`, on a leaf it does not
list and on a leaf bound for a text or jsonb column that no refusal guards
(docs/specs/CONVENTIONS.md, shared helpers).
"""

from __future__ import annotations

import datetime
import decimal
import enum
import ipaddress
import types
import typing
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Annotated, Any

import pydantic
from pydantic import AfterValidator, BaseModel
from pydantic.fields import FieldInfo
from pydantic_core import PydanticCustomError

NUL_TEXT_TYPE = "text_holds_nul"
NUL_TEXT_MESSAGE = "Value holds a NUL character, which no database column takes"


def refuse_nul(value: str) -> str:
    """Return `value`, or raise the `text_holds_nul` error when it holds a NUL."""
    if "\x00" in value:
        raise PydanticCustomError(NUL_TEXT_TYPE, NUL_TEXT_MESSAGE)
    return value


def _holds_nul(value: Any) -> bool:
    """True when `value`, or any string nested in it (a dict key included), holds a
    NUL. Walks with its own stack, so a deeply nested value cannot exhaust the
    interpreter's recursion limit."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            if "\x00" in item:
                return True
        elif isinstance(item, Mapping):
            stack.extend(item.keys())
            stack.extend(item.values())
        elif isinstance(item, (list, tuple, set, frozenset)):
            stack.extend(item)
    return False


def refuse_nul_deep(value: Any) -> Any:
    """Return `value`, or raise the `text_holds_nul` error when any string in it,
    at any depth and keys included, holds a NUL. For a value written to `jsonb`."""
    if _holds_nul(value):
        raise PydanticCustomError(NUL_TEXT_TYPE, NUL_TEXT_MESSAGE)
    return value


# A request string written to, or compared with, a text column: one holding a NUL
# character is refused with one 422 item of type `text_holds_nul`.
ColumnText = Annotated[str, AfterValidator(refuse_nul)]

REFUSERS: frozenset[Callable[..., Any]] = frozenset({refuse_nul, refuse_nul_deep})


@dataclass(frozen=True)
class TextField:
    """One string leaf of a request.

    `key` names a model field by the model that declares it
    (`WebhookCreate.description`), and any other parameter by its route, where it
    comes from, and its name (`GET /devices query search`, `POST /drivers body name`),
    with `[]` for a list, set, or tuple element, `{key}` and `{value}` for a dict's keys
    and values. `kind` is `str` for a string, `any` for a value that may hold a string
    at any depth (`Any`, `object`, a bare `dict` or `list`), and `other` for a type the
    walk does not know (an `UploadFile`, an `EmailStr`). `refused` is True when a
    refusal guards the leaf (on the leaf itself or on a container above it). `routes`
    lists each route (`METHOD /path`) that reaches it.
    """

    key: str
    kind: str
    refused: bool
    routes: tuple[str, ...]


_SCALARS_WITHOUT_TEXT = (bool, int, float, bytes, enum.Enum)
# Types that parse the request text into a value of their own, so no free text of the
# request reaches a column through them.
_PARSED_TYPES = (
    uuid.UUID,
    datetime.date,
    datetime.time,
    datetime.timedelta,
    decimal.Decimal,
    ipaddress.IPv4Address,
    ipaddress.IPv6Address,
    ipaddress.IPv4Network,
    ipaddress.IPv6Network,
    ipaddress.IPv4Interface,
    ipaddress.IPv6Interface,
    pydantic.AwareDatetime,
    pydantic.NaiveDatetime,
    pydantic.PastDatetime,
    pydantic.FutureDatetime,
    pydantic.PastDate,
    pydantic.FutureDate,
)


def _metadata_refuses(metadata: Iterable[Any], refusers: frozenset[Callable[..., Any]]) -> bool:
    return any(getattr(item, "func", None) in refusers for item in metadata)


def _walk(
    annotation: Any,
    key: str,
    refused: bool,
    refusers: frozenset[Callable[..., Any]],
    found: dict[str, tuple[str, bool]],
    seen_models: set[type],
) -> None:
    origin = typing.get_origin(annotation)
    args = typing.get_args(annotation)
    if origin is Annotated:
        meta_refuses = _metadata_refuses(annotation.__metadata__, refusers)
        _walk(args[0], key, refused or meta_refuses, refusers, found, seen_models)
        return
    if annotation is Any or annotation is object:
        _record(found, key, "any", refused)
        return
    if annotation is None or annotation is type(None):
        return
    if origin is typing.Literal:
        return
    if origin in (typing.Union, types.UnionType):
        for arg in args:
            _walk(arg, key, refused, refusers, found, seen_models)
        return
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        _walk_model(annotation, refusers, found, seen_models)
        return
    if isinstance(annotation, type) and issubclass(annotation, _SCALARS_WITHOUT_TEXT):
        # An enum's members are a fixed set, a `str` enum's included.
        return
    if isinstance(annotation, type) and issubclass(annotation, str):
        _record(found, key, "str", refused)
        return
    if origin is not None:
        container = origin if isinstance(origin, type) else None
        if container is not None and issubclass(container, Mapping):
            key_type, value_type = (args + (Any, Any))[:2] if args else (Any, Any)
            _walk(key_type, f"{key}{{key}}", refused, refusers, found, seen_models)
            _walk(value_type, f"{key}{{value}}", refused, refusers, found, seen_models)
            return
        if container is not None and issubclass(container, (list, tuple, set, frozenset)):
            for arg in args or (Any,):
                if arg is Ellipsis:
                    continue
                _walk(arg, f"{key}[]", refused, refusers, found, seen_models)
            return
        if container is not None and issubclass(container, Iterable):
            for arg in args or (Any,):
                _walk(arg, f"{key}[]", refused, refusers, found, seen_models)
            return
    if annotation in (dict, list, tuple, set, frozenset):
        _record(found, key, "any", refused)
        return
    alias_value = getattr(annotation, "__value__", None)
    if isinstance(annotation, typing.TypeAliasType) and alias_value is not None:
        _walk(alias_value, key, refused, refusers, found, seen_models)
        return
    if isinstance(annotation, type) and issubclass(annotation, _PARSED_TYPES):
        return
    # A type this walk does not know may hold text: it is a leaf of its own kind, so
    # a test that classifies every leaf must name it.
    _record(found, key, "other", refused)


def _record(found: dict[str, tuple[str, bool]], key: str, kind: str, refused: bool) -> None:
    previous = found.get(key)
    # A leaf reached twice (a union naming str twice) is refused only when every path
    # to it is.
    found[key] = (kind, refused if previous is None else (previous[1] and refused))


def _field_annotation(field: FieldInfo) -> Any:
    if field.metadata:
        return Annotated[(field.annotation, *field.metadata)]
    return field.annotation


def _walk_model(
    model: type[BaseModel],
    refusers: frozenset[Callable[..., Any]],
    found: dict[str, tuple[str, bool]],
    seen_models: set[type],
) -> None:
    if model in seen_models:
        return
    seen_models.add(model)
    for name, field in model.model_fields.items():
        _walk(
            _field_annotation(field),
            f"{model.__name__}.{name}",
            False,
            refusers,
            found,
            seen_models,
        )


def _dependants(dependant: Any) -> list[Any]:
    """A route's dependant and every dependency under it."""
    found: list[Any] = []
    stack = [dependant]
    while stack:
        current = stack.pop()
        found.append(current)
        stack.extend(current.dependencies)
    return found


def _route_leaves(
    route: Any, label: str, refusers: frozenset[Callable[..., Any]]
) -> dict[str, tuple[str, bool]]:
    found: dict[str, tuple[str, bool]] = {}
    for dependant in _dependants(route.dependant):
        for where, params in (
            ("body", dependant.body_params),
            ("query", dependant.query_params),
            ("path", dependant.path_params),
        ):
            for param in params:
                annotation = _field_annotation(param.field_info)
                key = f"{label} {where} {param.alias}"
                _walk(annotation, key, False, refusers, found, set())
    return found


def request_text_fields(
    app: Any, *, refusers: Iterable[Callable[..., Any]] = ()
) -> dict[str, TextField]:
    """Every string leaf of `app`'s request bodies, query parameters, and path
    parameters, by key (see `TextField`), over every route the OpenAPI document lists.

    A leaf counts as refused when `refuse_nul`, `refuse_nul_deep`, or one of the
    extra `refusers` (a service's own copy of the rule) is the `func` of a validator
    in the `Annotated` metadata of the leaf or of a container above it. A validator
    written as a `field_validator` or a `model_validator` is not seen. Header and
    cookie parameters are not walked, nor a body a route reads by hand.
    """
    from fastapi.routing import APIRoute, iter_route_contexts

    all_refusers = REFUSERS | frozenset(refusers)
    leaves: dict[str, tuple[str, bool]] = {}
    routes: dict[str, set[str]] = {}
    # The same walk the OpenAPI generator takes: a route of an included router
    # carries its prefix in the context's path.
    for context in iter_route_contexts(app.routes):
        route = context.original_route
        if not isinstance(route, APIRoute):
            continue
        label = f"{','.join(sorted(context.methods or ()))} {context.path}"
        for key, (kind, refused) in _route_leaves(route, label, all_refusers).items():
            _record(leaves, key, kind, refused)
            routes.setdefault(key, set()).add(label)
    return {
        key: TextField(key=key, kind=kind, refused=refused, routes=tuple(sorted(routes[key])))
        for key, (kind, refused) in sorted(leaves.items())
    }


# What a test may say about a leaf `request_text_fields` found. The first two must be
# guarded by a NUL refusal; the rest say why the leaf needs none.
TEXT_COLUMN = "text column"
JSONB_COLUMN = "jsonb column"
MUST_REFUSE = frozenset({TEXT_COLUMN, JSONB_COLUMN})
JSON_COLUMN = "json column"
ENCRYPTED_OR_HASHED = "encrypted or hashed"
FIXED_SET = "fixed set"
OWN_RULE = "own rule"
NOT_STORED = "not stored"
CANVAS = "canvas"
FILE = "file"
CLASSES = MUST_REFUSE | frozenset(
    {JSON_COLUMN, ENCRYPTED_OR_HASHED, FIXED_SET, OWN_RULE, NOT_STORED, CANVAS, FILE}
)


def classification_problems(
    fields: Mapping[str, TextField], classification: Mapping[str, tuple[str, str]]
) -> list[str]:
    """What is wrong between the leaves a service has and its classification of them,
    one line per problem, sorted; empty when nothing is.

    `classification` maps each leaf's key to `(class, reason)`: the class is one of
    `CLASSES`, and the reason says where the value goes (the column, or why it needs no
    refusal). A leaf with no entry, an entry with no leaf, an unknown class, an empty
    reason, and a leaf of a `MUST_REFUSE` class that no refusal guards are each a
    problem that names the key.
    """
    problems: list[str] = []
    for key, field in fields.items():
        if key not in classification:
            problems.append(f"unclassified: {key} ({', '.join(field.routes)})")
            continue
        kind, reason = classification[key]
        if kind not in CLASSES:
            problems.append(f"unknown class {kind!r}: {key}")
        elif not reason.strip():
            problems.append(f"no reason given: {key}")
        elif kind in MUST_REFUSE and not field.refused:
            problems.append(f"no NUL refusal guards {key}, classified {kind!r} ({reason})")
    for key in classification:
        if key not in fields:
            problems.append(f"classified but not found: {key}")
    return sorted(problems)
