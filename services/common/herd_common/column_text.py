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
  max_length=2000)`; the shape of the generated JSON schema does not change. A query,
  path, form, or embedded body parameter is written `Annotated[ColumnText, Query()]`
  (or `Path()`, `Form()`, `Body()`): FastAPI drops the validator when `ColumnText` is
  the whole annotation and the default is a parameter object (`name: ColumnText =
  Query()`, `= Query("abc")`, `= Path()`, `= Form()`, `= Body(embed=True)`), required
  or not, and keeps it for `ColumnText | None = Query(None)` and a bare
  `name: ColumnText`.
- `refuse_nul_deep`: the validator for a value written to a `jsonb` column, or handed
  to a driver that writes what it makes of it to a text column (a dict or list of any
  depth); it refuses a NUL in any string it holds, keys included. A `json` column
  stores a NUL escape, so it needs no refusal of its own.

`request_text_fields(app)` walks every route's request bodies, query parameters, and
path parameters, through every dependency, and returns each string leaf, with whether
one of these refusals guards it; each service's `test_request_text_nul.py` holds the
classification of its leaves as data and fails, through `classification_problems`, on
a leaf it does not list and on a leaf of a class that must refuse that no refusal
guards (docs/specs/CONVENTIONS.md, shared helpers). Those tests compare the body of a
refused request with `nul_text_refusal(*loc)`.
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
    """Return `value`, or raise the `text_holds_nul` error when it holds a NUL.

    It takes a string and nothing else: handed any other value (a list, a dict, None,
    as `AfterValidator(refuse_nul)` on a container or an optional would hand it) it
    raises `TypeError`, a programming error pydantic does not turn into a 422, so the
    wrong spelling fails the first request that reaches it instead of letting a NUL
    through (`"\\x00" in a_list` is True only for an element that is exactly
    `"\\x00"`). A container is refused with `refuse_nul_deep`.
    """
    if not isinstance(value, str):
        raise TypeError(
            f"refuse_nul takes a str, not {type(value).__name__}; a container takes refuse_nul_deep"
        )
    if "\x00" in value:
        raise PydanticCustomError(NUL_TEXT_TYPE, NUL_TEXT_MESSAGE)
    return value


def nul_text_refusal(*loc: str | int) -> dict[str, Any]:
    """The body of the 422 a NUL refusal at `loc` answers, through the ONE validation
    handler (each item exactly `{type, loc, msg}`): what a test compares a response's
    JSON with."""
    return {"detail": [{"type": NUL_TEXT_TYPE, "loc": list(loc), "msg": NUL_TEXT_MESSAGE}]}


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


# The string refusers a walk counts: `refuse_nul` and a service's own copies of it.
# `refuse_nul_deep` is the one deep refuser.
_Refusers = frozenset[Callable[..., Any]]


def _metadata_refuses(metadata: Iterable[Any], annotated: Any, refusers: _Refusers) -> bool:
    """True when an item of `metadata`, the `Annotated` metadata on `annotated`, is a
    validator that refuses a NUL in every value of that type.

    Only an `AfterValidator` counts: it runs on the value pydantic has already
    validated as `annotated`, so the refuser sees the type the walk sees. A
    `BeforeValidator` runs on the raw input, of any type: `refuse_nul` there raises
    `TypeError` for a JSON number sent to a `str` field (an unhandled error where the
    type check answers 422), and `refuse_nul_deep` there sees the input before
    pydantic builds the value. A `PlainValidator` replaces the type check (a number
    passes `refuse_nul_deep` and becomes the value of a `str` field). Pydantic refuses a
    one-argument function in a `WrapValidator` when the model is built. A serializer
    validates nothing. A string refuser counts only when `annotated` is a `str`; a
    deep refuser counts on any type.
    """
    on_str = isinstance(annotated, type) and issubclass(annotated, str)
    for item in metadata:
        if not isinstance(item, AfterValidator):
            continue
        if item.func is refuse_nul_deep or (on_str and item.func in refusers):
            return True
    return False


def _walk(
    annotation: Any,
    key: str,
    refused: bool,
    refusers: _Refusers,
    found: dict[str, tuple[str, bool]],
    seen_models: set[type],
) -> None:
    origin = typing.get_origin(annotation)
    args = typing.get_args(annotation)
    if origin is Annotated:
        meta_refuses = _metadata_refuses(annotation.__metadata__, args[0], refusers)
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
    if isinstance(origin, type) and issubclass(origin, Mapping):
        key_type, value_type = (args + (Any, Any))[:2]
        _walk(key_type, f"{key}{{key}}", refused, refusers, found, seen_models)
        _walk(value_type, f"{key}{{value}}", refused, refusers, found, seen_models)
        return
    if isinstance(origin, type) and issubclass(origin, Iterable):
        # A list, set, tuple, or any other iterable: its elements are its leaves. In a
        # list, tuple, set, or frozenset an Ellipsis only says the element type repeats
        # (`tuple[str, ...]`), so it is no leaf; in any other iterable it is walked like
        # any argument and reads as a leaf of another kind, which no refusal guards.
        plain = issubclass(origin, (list, tuple, set, frozenset))
        for arg in args or (Any,):
            if arg is not Ellipsis or not plain:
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
    # A leaf reached twice is refused only when every path to it is: a union naming
    # `str` twice (pydantic takes the value through the member that does not refuse
    # it), a model two routes share, and a parameter a route and one of its
    # dependencies both declare (stricter than FastAPI, which refuses the request when
    # either refuses: the walk then asks for a refusal on both).
    found[key] = (kind, refused if previous is None else (previous[1] and refused))


def _field_annotation(field: FieldInfo) -> Any:
    if field.metadata:
        return Annotated[(field.annotation, *field.metadata)]
    return field.annotation


def _walk_model(
    model: type[BaseModel],
    refusers: _Refusers,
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


def _route_leaves(route: Any, label: str, refusers: _Refusers) -> dict[str, tuple[str, bool]]:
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

    A leaf counts as refused when an `AfterValidator` in the `Annotated` metadata of
    the leaf, or of a container above it, has as its `func` either `refuse_nul` (or
    one of the extra `refusers`, a service's own copy of that string rule) on a `str`
    annotation, or `refuse_nul_deep` on an annotation of any type. A string refuser
    on a container, a refuser in any other validator class or in a serializer, and a
    validator written as a `field_validator` or a `model_validator` do not count.
    Header and cookie parameters are not walked, nor a body a route reads by hand.
    The walk follows every dependency of a route (a `Depends()` function or class
    declaring query, path, or body parameters).
    """
    from fastapi.routing import APIRoute, iter_route_contexts

    all_refusers = frozenset({refuse_nul, *refusers})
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


# What a test may say about a leaf `request_text_fields` found. The first three must
# be guarded by a NUL refusal; the rest say why the leaf needs none.
TEXT_COLUMN = "text column"
JSONB_COLUMN = "jsonb column"
# A value a driver is handed (a run's `method_kwargs`, a configuration a device is
# sent), stored as `json` but turned by the driver into lines its transcript writes
# to a text column.
THROUGH_A_DRIVER = "reaches a text column through a driver"
MUST_REFUSE = frozenset({TEXT_COLUMN, JSONB_COLUMN, THROUGH_A_DRIVER})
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


_CLASS_LIST = "the classes are " + ", ".join(repr(name) for name in sorted(CLASSES))
_TO_REFUSE = (
    "a leaf of class "
    + ", ".join(repr(name) for name in sorted(MUST_REFUSE))
    + " is refused by the ColumnText type when it is a str, by "
    "AfterValidator(refuse_nul_deep) when it is any other type"
)
_TO_CLASSIFY = (
    "add it to CLASSIFICATION in the service's tests/test_request_text_nul.py as "
    f"(class, reason); {_CLASS_LIST}; {_TO_REFUSE}"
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
            problems.append(f"unclassified: {key} ({', '.join(field.routes)}): {_TO_CLASSIFY}")
            continue
        kind, reason = classification[key]
        if kind not in CLASSES:
            problems.append(f"unknown class {kind!r}: {key}: {_CLASS_LIST}")
        elif not reason.strip():
            problems.append(f"no reason given: {key}")
        elif kind in MUST_REFUSE and not field.refused:
            problems.append(
                f"no NUL refusal guards {key}, classified {kind!r} ({reason}): {_TO_REFUSE}"
            )
    for key in classification:
        if key not in fields:
            problems.append(f"classified but not found: {key}")
    return sorted(problems)
