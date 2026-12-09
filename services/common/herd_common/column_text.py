"""The ONE refusal of a NUL character in request text bound for PostgreSQL (#1764), and
the check that a request string written to a `varchar(n)` column is bounded by it
(#1803).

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
- `column_text(n)`: `ColumnText` of at most `n` characters, for a string written to a
  `String(n)` column. PostgreSQL refuses a longer value (SQLSTATE 22001,
  `StringDataRightTruncationError`) and SQLite stores it, so without the bound the
  write answers 500 and only the live database shows it.
- `refuse_nul_deep`: the validator for a value written to a `jsonb` column, or handed
  to a driver that writes what it makes of it to a text column (a dict or list of any
  depth); it refuses a NUL in any string it holds, keys included. A `json` column
  stores a NUL escape, so it needs no refusal of its own.

`request_text_fields(app)` walks every route's request bodies, query parameters, and
path parameters, through every dependency, and returns each string leaf, with whether
one of these refusals guards it and the length bound its metadata sets (which can
differ from what pydantic enforces: `request_text_fields` lists where); each
service's `test_request_text_nul.py` holds the classification of its leaves as data
and fails, through `classification_problems`, on a leaf it does not list, on a leaf
of a class that must refuse that no refusal guards, on a leaf classified as written to
a text column that names no column (`written_to(Model.column)`), and on a leaf written
to a `String(n)` column whose bound is missing or larger than `n`; and, through
`column_coverage_problems`, on a `String(n)` column of the service's models that no
classified leaf is written to and that its exemption table does not name
(docs/specs/CONVENTIONS.md, shared helpers). Those tests compare the body of a refused
request with `nul_text_refusal(*loc)`.
"""

from __future__ import annotations

import collections
import collections.abc
import datetime
import decimal
import enum
import ipaddress
import types
import typing
import uuid
from collections.abc import AsyncIterable, Callable, Container, Iterable, Mapping
from dataclasses import dataclass
from typing import Annotated, Any

import pydantic
from pydantic import AfterValidator, BaseModel, Field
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
    NUL. It looks inside a mapping, a list, a tuple, a set, a frozenset, and a `deque`,
    and in nothing else. Walks with its own stack, so a deeply nested value cannot
    exhaust the interpreter's recursion limit."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            if "\x00" in item:
                return True
        elif isinstance(item, Mapping):
            stack.extend(item.keys())
            stack.extend(item.values())
        elif isinstance(item, (list, tuple, set, frozenset, collections.deque)):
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


def column_text(max_length: int) -> Any:
    """`ColumnText` of at most `max_length` characters, for a string written to a
    `String(max_length)` column (#1803): a longer value is one 422 item of type
    `string_too_long`, `String should have at most {max_length} characters`. The bound
    sits inside the type, before the NUL refusal; `ColumnText | None =
    Field(max_length=n)` bounds the same characters but answers `too_long`, `Value
    should have at most n items after validation, not m`, because pydantic applies a
    bound outside a validator to the validated value. Python's `len` counts code
    points, the characters PostgreSQL counts for a `varchar(n)` in a UTF-8 database."""
    return Annotated[str, Field(max_length=max_length), AfterValidator(refuse_nul)]


@dataclass(frozen=True)
class TextField:
    """One string leaf of a request.

    `key` names a model field by the model that declares it
    (`WebhookCreate.description`), and any other parameter by its route, where it
    comes from, and its name (`GET /devices query search`, `POST /drivers body name`),
    with `[]` for an element of a list, set, tuple, or other iterable, `{key}` and
    `{value}` for a dict's keys and values. `kind` is `str` for a string, `any` for a
    value that may hold a string at any depth (`Any`, `object`, a bare `dict` or
    `list`), and `other` for a type the walk does not know (an `UploadFile`, an
    `EmailStr`). `refused` is True when a refusal guards the leaf (on the leaf itself
    or on a container above it), the leaf is no `other`, and every collection on its
    path is one the walk's allowlist names (see `request_text_fields`). `routes` lists
    each route (`METHOD /path`) that reaches it. `max_length` is the most characters a
    `str` leaf takes, as pydantic enforces it (see `request_text_fields`), and None when
    nothing bounds it, the leaf is no `str`, or a collection outside the allowlist lies
    on its path.
    """

    key: str
    kind: str
    refused: bool
    routes: tuple[str, ...]
    max_length: int | None = None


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


def _metadata_max_length(metadata: Iterable[Any]) -> int | None:
    """The length bound an item of `metadata` sets, the last one that sets one:
    `Field(max_length=n)`, `Query(max_length=n)` (and the other parameter functions),
    which hold it as `annotated_types.MaxLen(n)` in their own metadata, and any item
    with an integer `max_length` (`MaxLen(n)`, `Len(..., n)`,
    `StringConstraints(max_length=n)`). Pydantic applies the items in order, so a
    later one overrides an earlier one."""
    found: int | None = None
    for item in metadata:
        if isinstance(item, FieldInfo):
            inner = _metadata_max_length(item.metadata)
        else:
            inner = getattr(item, "max_length", None)
        if isinstance(inner, int) and not isinstance(inner, bool):
            found = inner
    return found


# What the walk records of a leaf: (kind, refused, max_length).
_Leaf = tuple[str, bool, int | None]

# The collections pydantic validates element by element while it builds the value
# (#1817), so a refusal or a bound on an element, or `refuse_nul_deep` on the
# container, answers the 422 before the route runs. The ONLY collections a refusal or
# a bound reaches through: each is matched exactly (every collection is a subclass of
# `Iterable`), and every other iterable or container class (`Iterable`, `Iterator`,
# `Generator`, `Collection`, `Reversible`, `Container`, the async iterables, a mapping
# not listed here) leaves the leaves below it unguarded and unbounded.
_EAGER_COLLECTIONS: tuple[type, ...] = (
    list,
    tuple,
    set,
    frozenset,
    collections.deque,
    collections.abc.Sequence,
    collections.abc.MutableSequence,
    collections.abc.Set,
    collections.abc.MutableSet,
)
_EAGER_MAPPINGS: tuple[type, ...] = (
    dict,
    collections.abc.Mapping,
    collections.abc.MutableMapping,
    collections.OrderedDict,
    collections.defaultdict,
    collections.Counter,
)


def _collection_class(annotation: Any, origin: Any) -> Any:
    """The class a collection annotation is built on: the origin of a generic (`list`
    for `list[str]`, `collections.abc.Iterable` for `typing.Iterable[str]`), or, with
    no origin, a class of `collections` or `collections.abc` written bare
    (`collections.abc.Iterable`, `collections.deque`), which pydantic reads as holding
    `Any`. None for anything else: a bare `dict` or `list` is a leaf of kind `any`, and
    a class of another module (a `NamedTuple`, a `TypedDict`) is no collection here."""
    if origin is not None:
        return origin
    if isinstance(annotation, type) and annotation.__module__ in (
        "collections",
        "collections.abc",
    ):
        return annotation
    return None


def _walk(
    annotation: Any,
    key: str,
    refused: bool,
    refusers: _Refusers,
    found: dict[str, _Leaf],
    seen_models: set[tuple[type, bool]],
    bound: int | None = None,
    lazy: bool = False,
) -> None:
    # `bound` is the length bound an `Annotated` above this annotation sets, carried
    # through unions and type aliases only: pydantic applies a bound on `str | None` to
    # the `str`, and a bound on a container to its own length, never to its elements.
    # `lazy` is True below an iterable or container class outside `_EAGER_COLLECTIONS`
    # and `_EAGER_MAPPINGS`: no refusal and no bound found there guards a leaf, so
    # every leaf below it is recorded unguarded and unbounded (#1817).
    if lazy:
        refused, bound = False, None
    origin = typing.get_origin(annotation)
    args = typing.get_args(annotation)
    if origin is Annotated:
        meta_refuses = _metadata_refuses(annotation.__metadata__, args[0], refusers)
        # The bound of an outer `Annotated` is applied after the inner one's, so it wins.
        if bound is None:
            bound = _metadata_max_length(annotation.__metadata__)
        _walk(args[0], key, refused or meta_refuses, refusers, found, seen_models, bound, lazy)
        return
    if annotation is Any or annotation is object:
        _record(found, key, "any", refused, None)
        return
    if annotation is None or annotation is type(None):
        return
    if origin is typing.Literal:
        return
    if origin in (typing.Union, types.UnionType):
        for arg in args:
            _walk(arg, key, refused, refusers, found, seen_models, bound, lazy)
        return
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        _walk_model(annotation, refusers, found, seen_models, lazy)
        return
    if isinstance(annotation, type) and issubclass(annotation, _SCALARS_WITHOUT_TEXT):
        # An enum's members are a fixed set, a `str` enum's included.
        return
    if isinstance(annotation, type) and issubclass(annotation, str):
        _record(found, key, "str", refused, bound)
        return
    container = _collection_class(annotation, origin)
    if isinstance(container, type) and issubclass(container, Mapping):
        # A mapping outside `_EAGER_MAPPINGS` is walked as a lazily validated one.
        inner_lazy = lazy or container not in _EAGER_MAPPINGS
        key_type, value_type = (args + (Any, Any))[:2]
        _walk(key_type, f"{key}{{key}}", refused, refusers, found, seen_models, None, inner_lazy)
        _walk(
            value_type, f"{key}{{value}}", refused, refusers, found, seen_models, None, inner_lazy
        )
        return
    if container in _EAGER_COLLECTIONS:
        # Its elements are its leaves. In a list, tuple, set, or frozenset an Ellipsis
        # only says the element type repeats (`tuple[str, ...]`), so it is no leaf; in
        # the others it is walked like any argument and reads as a leaf of another kind,
        # which no refusal guards.
        plain = container in (list, tuple, set, frozenset)
        for arg in args or (Any,):
            if arg is not Ellipsis or not plain:
                _walk(arg, f"{key}[]", refused, refusers, found, seen_models, None, lazy)
        return
    if isinstance(container, type) and issubclass(container, (Iterable, AsyncIterable, Container)):
        # Any other iterable or container: pydantic checks its elements only as the
        # route iterates it, or builds no model with it unless arbitrary types are
        # allowed and then checks only the instance. Only the first argument is the
        # element type: a `Generator`'s send and return types are no request data.
        element = args[0] if args else Any
        _walk(element, f"{key}[]", False, refusers, found, seen_models, None, lazy=True)
        return
    if annotation in (dict, list, tuple, set, frozenset):
        _record(found, key, "any", refused, None)
        return
    alias_value = getattr(annotation, "__value__", None)
    if isinstance(annotation, typing.TypeAliasType) and alias_value is not None:
        _walk(alias_value, key, refused, refusers, found, seen_models, bound, lazy)
        return
    if isinstance(annotation, type) and issubclass(annotation, _PARSED_TYPES):
        return
    # A type this walk does not know may hold text: it is a leaf of its own kind, so
    # a test that classifies every leaf must name it. No refusal above it counts: the
    # walk cannot tell what `refuse_nul_deep` sees of it (a dataclass, a `SecretStr`,
    # an alias it does not resolve), so it is recorded unguarded (#1817).
    _record(found, key, "other", False, None)


def _record(
    found: dict[str, _Leaf], key: str, kind: str, refused: bool, max_length: int | None
) -> None:
    previous = found.get(key)
    if previous is None:
        found[key] = (kind, refused, max_length)
        return
    # A leaf reached twice is refused only when every path to it is: a union naming
    # `str` twice (pydantic takes the value through the member that does not refuse
    # it), a model two routes share, and a parameter a route and one of its
    # dependencies both declare (stricter than FastAPI, which refuses the request when
    # either refuses: the walk then asks for a refusal on both). Its bound is the
    # loosest of its paths', and none when one path has none, by the same reasoning.
    _, was_refused, was_bounded = previous
    loosest = None if was_bounded is None or max_length is None else max(was_bounded, max_length)
    found[key] = (kind, was_refused and refused, loosest)


def _field_annotation(field: FieldInfo) -> Any:
    if field.metadata:
        return Annotated[(field.annotation, *field.metadata)]
    return field.annotation


def _walk_model(
    model: type[BaseModel],
    refusers: _Refusers,
    found: dict[str, _Leaf],
    seen_models: set[tuple[type, bool]],
    lazy: bool = False,
) -> None:
    # A model is walked at most once per parameter outside a lazily validated iterable
    # and at most once inside one, so its fields are recorded unguarded when a lazy path
    # reaches them, whichever path the walk takes first, and a model that holds itself
    # ends the walk.
    if (model, lazy) in seen_models:
        return
    seen_models.add((model, lazy))
    for name, field in model.model_fields.items():
        _walk(
            _field_annotation(field),
            f"{model.__name__}.{name}",
            False,
            refusers,
            found,
            seen_models,
            None,
            lazy,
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


def _route_leaves(route: Any, label: str, refusers: _Refusers) -> dict[str, _Leaf]:
    found: dict[str, _Leaf] = {}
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
    """Every string leaf of `app`'s request bodies (form fields included), query
    parameters, and path parameters, by key (see `TextField`), over every route the
    OpenAPI document lists.

    A leaf counts as refused when an `AfterValidator` in the `Annotated` metadata of
    the leaf, or of a container above it, has as its `func` either `refuse_nul` (or
    one of the extra `refusers`, a service's own copy of that string rule) on a `str`
    annotation, or `refuse_nul_deep` on an annotation of any type. A string refuser
    on a container, a refuser in any other validator class or in a serializer, and a
    validator written as a `field_validator` or a `model_validator` do not count.
    A leaf of kind `other` is never refused: the walk cannot tell what
    `refuse_nul_deep` sees of it.

    A refusal or a bound reaches a leaf only through the collections pydantic
    validates element by element as it builds the model, the walk's allowlist (#1817),
    each matched exactly (not a subclass), in any spelling (`list` or `typing.List`,
    `collections.abc.Sequence` or `typing.Sequence`): `list`,
    `tuple`, `set`, `frozenset`, `deque`, `Sequence`, `MutableSequence`, `Set`
    (`AbstractSet`), `MutableSet`, and the mappings `dict`, `Mapping`,
    `MutableMapping`, `OrderedDict`, `defaultdict`, `Counter`. A leaf below any other
    iterable or container class (`Iterable`, `Iterator`, `Generator`, `Collection`,
    `Reversible`, `Container`, `AsyncIterable`, `AsyncIterator`, `AsyncGenerator`, a
    `ChainMap`, a user class) is unguarded and has no `max_length`, whatever refusal
    or bound sits on its element type or on the container: pydantic checks the
    elements of an `Iterable` or a `Generator` only as the route iterates it (a
    `ColumnText` element there answers 500, not the 422, and `refuse_nul_deep` on the
    container sees the iterator and passes a NUL), and builds no model with the others
    unless arbitrary types are allowed, when it checks only that the value is an
    instance. A class of `collections` or `collections.abc` written bare
    (`collections.abc.Iterable`, `collections.deque`) is read as holding `Any`, as
    pydantic reads it.

    A `str` leaf's `max_length` is the bound the `Annotated` metadata on it, or on a
    union holding it, sets (see `_metadata_max_length`); a bound on a container bounds
    the container, not its elements, and a length checked in a `field_validator`, a
    `model_validator`, a pattern, or the route's own code does not count. Where two
    bounds apply, the walk reads the last item of one `Annotated`, and an outer
    `Annotated`'s over an inner one's.

    What `max_length` cannot see (#1803), each pinned in `tests/test_column_text.py`:

    - where an inner bound sits in a type with a validator of its own (`ColumnText`,
      `column_text(n)`), pydantic enforces it and an outer one both, so the tighter
      wins; where the walk reads the looser one (a reused alias with a looser outer
      bound, a looser `Annotated` bound beside a tighter `Field()` default, a looser
      bound on an optional around a bounded type), it reports more than pydantic lets
      through, so the check can ask for a bound already held (no shape measured
      reads tighter than pydantic enforces);
    - a `PlainValidator` or a `WrapValidator` after the bound, and a `field_validator`
      in wrap mode, can return the value without running the bound: the walk still
      reads it, and pydantic takes a longer value;
    - an `AfterValidator` that lengthens the value runs after the bound: the walk reads
      the bound, and what is stored is longer.

    A leaf that is no `str` (an `UploadFile`, an `EmailStr`) has no `max_length`;
    written to a `String(n)` column it is held by `written_to(..., held_to=...)`, and
    written only to `text` columns it needs none.
    Header and cookie parameters are not walked, nor a body a route reads by hand.
    The walk follows every dependency of a route (a `Depends()` function or class
    declaring query, path, or body parameters).
    """
    from fastapi.routing import APIRoute, iter_route_contexts

    all_refusers = frozenset({refuse_nul, *refusers})
    leaves: dict[str, _Leaf] = {}
    routes: dict[str, set[str]] = {}
    # The same walk the OpenAPI generator takes: a route of an included router
    # carries its prefix in the context's path.
    for context in iter_route_contexts(app.routes):
        route = context.original_route
        if not isinstance(route, APIRoute):
            continue
        label = f"{','.join(sorted(context.methods or ()))} {context.path}"
        for key, (kind, refused, bound) in _route_leaves(route, label, all_refusers).items():
            _record(leaves, key, kind, refused, bound)
            routes.setdefault(key, set()).add(label)
    return {
        key: TextField(
            key=key,
            kind=kind,
            refused=refused,
            routes=tuple(sorted(routes[key])),
            max_length=bound,
        )
        for key, (kind, refused, bound) in sorted(leaves.items())
    }


# What a test may say about a leaf `request_text_fields` found. The first five must
# be guarded by a NUL refusal; the rest say why the leaf needs none.
# Written to a text or varchar column of this service: the entry names each column
# (`written_to`), and a `String(n)` column asks for a length bound (#1803).
TEXT_COLUMN = "text column"
# Compared with a text or varchar column (a filter, a lookup key) and never written: a
# value longer than the column matches no row, on PostgreSQL as on SQLite, so it needs
# no length bound.
COMPARED_WITH_TEXT = "compared with a text column"
# Sent to another service, which writes it to a column and bounds it at its own
# request.
FORWARDED_TEXT = "forwarded to another service's text column"
JSONB_COLUMN = "jsonb column"
# A value a driver is handed (a run's `method_kwargs`, a configuration a device is
# sent), stored as `json` but turned by the driver into lines its transcript writes
# to a text column.
THROUGH_A_DRIVER = "reaches a text column through a driver"
MUST_REFUSE = frozenset(
    {TEXT_COLUMN, COMPARED_WITH_TEXT, FORWARDED_TEXT, JSONB_COLUMN, THROUGH_A_DRIVER}
)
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


def _column(column: Any) -> Any:
    """The `Column` behind a mapped attribute (`Model.name`) or a `Column` itself."""
    clause = getattr(column, "__clause_element__", None)
    return clause() if clause is not None else column


def _column_name(column: Any) -> str:
    resolved = _column(column)
    return f"{resolved.table.name}.{resolved.name}"


def column_length(column: Any) -> int | None:
    """The most characters `column` holds: `n` for a `String(n)` (`varchar(n)`), None
    for a column with no length (`Text`, a `String()` with none)."""
    length = getattr(_column(column).type, "length", None)
    return length if isinstance(length, int) else None


def written_to(
    *columns: Any, note: str = "", kind: str = TEXT_COLUMN, held_to: int | None = None
) -> tuple:
    """The classification of a leaf a route writes to each of `columns` (model
    attributes, `Model.name`): `(kind, reason, columns)`, the reason naming each column
    and then `note`, and `held_to` after them when it is given. `classification_problems`
    reads each column's length from the model, so a `String(n)` column asks the leaf
    for a `max_length` of at most `n`. `kind` is `TEXT_COLUMN` unless the leaf's NUL is
    handled by a rule of its own (`OWN_RULE`) or it is one of a fixed set (`FIXED_SET`).

    `held_to` is, for an `OWN_RULE` or `FIXED_SET` leaf only, the most characters that
    rule or set lets through, where the walk reads no bound (an `EmailStr`, a
    validator, a set's longest member, an uploaded file's name): the check holds it to
    the column in place of the walk's `max_length`. Read it from the rule or the set
    itself (`max(map(len, MEMBERS))`), never retype it, and pin the rule's bound where
    the rule lives."""
    if not columns:
        raise TypeError("written_to takes at least one column")
    if held_to is not None and kind not in (OWN_RULE, FIXED_SET):
        raise TypeError(f"held_to is for a {OWN_RULE!r} or {FIXED_SET!r} leaf, not {kind!r}")
    names = ", ".join(_column_name(column) for column in columns)
    reason = f"{names}; {note}" if note else names
    if held_to is None:
        return (kind, reason, tuple(columns))
    return (kind, reason, tuple(columns), held_to)


_CLASS_LIST = "the classes are " + ", ".join(repr(name) for name in sorted(CLASSES))
_TO_REFUSE = (
    "a leaf of class "
    + ", ".join(repr(name) for name in sorted(MUST_REFUSE))
    + " is refused by the ColumnText type when it is a str, by "
    "AfterValidator(refuse_nul_deep) when it is any other type"
)
_TO_CLASSIFY = (
    "add it to CLASSIFICATION in the service's tests/test_request_text_nul.py as "
    f"(class, reason), or written_to(Model.column, ...) when a route writes it to a "
    f"column; {_CLASS_LIST}; {_TO_REFUSE}"
)
_TO_NAME_COLUMNS = (
    "classify it as written_to(Model.column, ...) naming each column a route writes it "
    f"to, or as {COMPARED_WITH_TEXT!r} or {FORWARDED_TEXT!r} when no route here writes it"
)
_TO_BOUND = (
    "Field(max_length=...) on a body field, Query(max_length=...), Path(...), or "
    "Form(...) on a parameter"
)


def _bound_problem(
    key: str, field: TextField, columns: tuple, held_to: int | None = None
) -> str | None:
    """The problem with `field`'s length bound against the `columns` it is written to,
    or None. Only `String(n)` columns ask for a bound: a leaf written only to text
    columns has none to meet, whatever its kind. Against a `String(n)`, a `str` leaf
    needs a `max_length` no larger than the shortest `n` among them, and a leaf of any
    other kind is a problem, since it carries no bound the walk can read. A `held_to`
    (see `written_to`) stands for the leaf's bound in place of what the walk reads."""
    lengths = [(column_length(c), c) for c in columns if column_length(c) is not None]
    if not lengths:
        # Only text columns: no length to hold the leaf to, whatever its kind.
        return None
    length, column = min(lengths, key=lambda pair: pair[0])
    where = f"{_column_name(column)} varchar({length})"
    if held_to is not None:
        if held_to > length:
            return (
                f"{key} is held to {held_to} characters by its own rule or set, written to "
                f"{where}: hold it to {length}"
            )
        return None
    if field.kind != "str":
        return (
            f"no length bound the walk can read guards {key}, a leaf of kind "
            f"{field.kind!r} written to {where}"
        )
    if field.max_length is None:
        return (
            f"no length bound guards {key}, written to {where}: give it "
            f"max_length={length} ({_TO_BOUND})"
        )
    if field.max_length > length:
        return (
            f"{key} takes {field.max_length} characters, written to {where}: lower its "
            f"max_length to {length}"
        )
    return None


def classification_problems(
    fields: Mapping[str, TextField], classification: Mapping[str, tuple]
) -> list[str]:
    """What is wrong between the leaves a service has and its classification of them,
    one line per problem, sorted; empty when nothing is.

    `classification` maps each leaf's key to `(class, reason)`, or to `(class, reason,
    columns)` or `(class, reason, columns, held_to)` (as `written_to` builds them) for
    a leaf a route writes to those columns:
    the class is one of `CLASSES`, and the reason says where the value goes (the
    column, or why it needs no refusal). A leaf with no entry, an entry with no leaf,
    an unknown class, an empty reason, a leaf of a `MUST_REFUSE` class that no refusal
    guards, a `TEXT_COLUMN` leaf that names no column, and a leaf written to a
    `String(n)` column whose bound (its `held_to`, else its `max_length`) is missing
    or larger than `n` are each a problem that names the key (#1803).
    """
    problems: list[str] = []
    for key, field in fields.items():
        if key not in classification:
            problems.append(f"unclassified: {key} ({', '.join(field.routes)}): {_TO_CLASSIFY}")
            continue
        kind, reason, *rest = classification[key]
        columns: tuple = rest[0] if rest else ()
        held_to: int | None = rest[1] if len(rest) > 1 else None
        if kind not in CLASSES:
            problems.append(f"unknown class {kind!r}: {key}: {_CLASS_LIST}")
            continue
        if not reason.strip():
            problems.append(f"no reason given: {key}")
            continue
        if kind in MUST_REFUSE and not field.refused:
            problems.append(
                f"no NUL refusal guards {key}, classified {kind!r} ({reason}): {_TO_REFUSE}"
            )
        if kind == TEXT_COLUMN and not columns:
            problems.append(
                f"no column named for {key}, classified {kind!r} ({reason}): {_TO_NAME_COLUMNS}"
            )
        if columns:
            bound = _bound_problem(key, field, columns, held_to)
            if bound is not None:
                problems.append(bound)
    for key in classification:
        if key not in fields:
            problems.append(f"classified but not found: {key}")
    return sorted(problems)


def _string_columns(metadata: Any) -> dict[str, Any]:
    """Every `String(n)` (`varchar(n)`) column of `metadata`'s tables, by
    `table.column`. An `Enum` column is a `String` to SQLAlchemy, but its values are
    the enum's members, held by the request's enum type, so it is left out; so is a
    `String()` with no length, which is `text`."""
    from sqlalchemy import Enum, String

    found = {}
    for table in metadata.tables.values():
        for column in table.columns:
            if isinstance(column.type, Enum) or not isinstance(column.type, String):
                continue
            if column_length(column) is not None:
                found[f"{table.name}.{column.name}"] = column
    return found


_TO_COVER = (
    "classify each request string a route writes to it as written_to(<Model>.<column>, "
    "...) in CLASSIFICATION, or, when no request string reaches it, add it to "
    "COLUMN_EXEMPTIONS in the service's tests/test_request_text_nul.py with the reason "
    "(set by the server, a hash, a name from the caller's token, an id)"
)


def column_coverage_problems(
    metadata: Any, classification: Mapping[str, tuple], exemptions: Mapping[str, str]
) -> list[str]:
    """What is wrong between a service's `String(n)` columns and its classification,
    one line per problem, sorted; empty when nothing is (#1803).

    `metadata` is the service's model metadata (`Base.metadata`, with every model
    imported), `classification` its `CLASSIFICATION`, and `exemptions` maps
    `table.column` to the reason no request string reaches that column. Every
    `String(n)` column must be named by at least one `written_to` entry or be exempt,
    not both; an exemption must name a `String(n)` column of `metadata` and give a
    reason. Each problem names the column and says what to edit.

    What it catches: a leaf whose classification names the wrong column, or calls a
    written leaf compared, forwarded, its own rule, or a fixed set, when that leaf is
    the only one the classification names for its real column; that column is then
    named by none. What it cannot catch: the same mistake on a leaf whose column
    another entry names too, and a value a route derives from a request string (the
    exemption's reason has to say so).
    """
    columns = _string_columns(metadata)
    named: dict[str, list[str]] = {}
    for key, entry in classification.items():
        for column in entry[2] if len(entry) > 2 else ():
            named.setdefault(_column_name(column), []).append(key)
    problems: list[str] = []
    for name, column in columns.items():
        where = f"{name} varchar({column_length(column)})"
        if name in named and name in exemptions:
            problems.append(
                f"{where} is exempt but written_to by {', '.join(sorted(named[name]))}: "
                "remove it from COLUMN_EXEMPTIONS"
            )
        elif name not in named and name not in exemptions:
            problems.append(f"no request string is classified as written to {where}: {_TO_COVER}")
    for name, reason in exemptions.items():
        if name not in columns:
            problems.append(
                f"exempt but no String(n) column of the models: {name}: remove it from "
                "COLUMN_EXEMPTIONS"
            )
        elif not reason.strip():
            problems.append(f"exempt with no reason: {name}")
    return sorted(problems)
