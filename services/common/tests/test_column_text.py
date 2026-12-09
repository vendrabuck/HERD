"""herd_common.column_text: the NUL refusal for request text bound for PostgreSQL, the
walk that finds every string leaf of an app's requests, and the classification check
each service's test runs over that walk (issue #1764)."""

from __future__ import annotations

import collections
import collections.abc
import dataclasses
import enum
import functools
import types
import typing
import uuid
from collections import deque
from collections.abc import Generator, Iterable, Sequence
from typing import Annotated, Any, Literal, Optional, Union

import pydantic
import pytest
from fastapi import Body, Depends, FastAPI, Form, Path, Query, UploadFile
from fastapi.testclient import TestClient
from herd_common.column_text import (
    CANVAS,
    COMPARED_WITH_TEXT,
    FIXED_SET,
    FORWARDED_TEXT,
    JSON_COLUMN,
    JSONB_COLUMN,
    NUL_TEXT_MESSAGE,
    NUL_TEXT_TYPE,
    OWN_RULE,
    TEXT_COLUMN,
    THROUGH_A_DRIVER,
    ColumnText,
    TextField,
    classification_problems,
    column_coverage_problems,
    column_length,
    column_text,
    nul_text_refusal,
    refuse_nul,
    refuse_nul_deep,
    request_text_fields,
    written_to,
)
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PlainSerializer,
    PlainValidator,
    SecretStr,
    StringConstraints,
    ValidationError,
    WrapValidator,
    create_model,
    field_validator,
)
from pydantic.errors import PydanticSchemaGenerationError
from sqlalchemy import Enum, Integer, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

REFUSED_TEXT = ["\x00", "a\x00", "\x00a", "a\x00b"]
TAKEN_TEXT = ["", "a", "tab\there", "line\nbreak", "cr\rlf", "\x01\x1f\x7f", " ", "\U0001d11e"]


class _Named(BaseModel):
    name: ColumnText
    note: ColumnText | None = None


@pytest.mark.parametrize("text", REFUSED_TEXT)
def test_a_string_holding_a_nul_is_refused_at_its_field(text):
    with pytest.raises(ValidationError) as exc:
        _Named(name="ok", note=text)
    errors = exc.value.errors(include_input=False, include_url=False)
    assert errors == [{"type": NUL_TEXT_TYPE, "loc": ("note",), "msg": NUL_TEXT_MESSAGE}]


@pytest.mark.parametrize("text", TAKEN_TEXT)
def test_a_string_with_no_nul_passes_unchanged(text):
    assert _Named(name=text).name == text
    assert refuse_nul(text) == text


def test_the_wording_is_cablings_since_topo_shape_9():
    assert NUL_TEXT_TYPE == "text_holds_nul"
    assert NUL_TEXT_MESSAGE == "Value holds a NUL character, which no database column takes"


def test_the_refusal_body_is_one_item_of_exactly_type_loc_and_msg():
    assert nul_text_refusal("body", "items", 0, "name") == {
        "detail": [
            {
                "type": "text_holds_nul",
                "loc": ["body", "items", 0, "name"],
                "msg": "Value holds a NUL character, which no database column takes",
            }
        ]
    }


@pytest.mark.parametrize(
    "value",
    [
        "a\x00",
        {"k": "a\x00"},
        {"a\x00": 1},
        [1, {"k": ["x", "\x00"]}],
        {"outer": {"inner": ("t", {"x\x00": None})}},
        deque(["ok", "a\x00"]),
        {"k": deque(["x", "\x00"])},
        [deque([("t", "\x00")])],
    ],
    ids=[
        "string",
        "value",
        "key",
        "nested-list",
        "nested-key",
        "deque",
        "dict-deque",
        "list-deque",
    ],
)
def test_the_deep_refusal_finds_a_nul_at_any_depth_keys_included(value):
    with pytest.raises(Exception) as exc:
        refuse_nul_deep(value)
    assert exc.value.type == NUL_TEXT_TYPE
    assert str(exc.value) == NUL_TEXT_MESSAGE


@pytest.mark.parametrize(
    "value",
    [None, 1, 1.5, True, "a\tb", {"k": "v"}, [{"k": ["x", "y"]}], {"n": {"m": 2}}],
)
def test_the_deep_refusal_passes_a_value_with_no_nul(value):
    assert refuse_nul_deep(value) == value


def test_the_deep_refusal_walks_past_the_recursion_limit():
    value: Any = "\x00"
    for _ in range(5000):
        value = [value]
    with pytest.raises(Exception) as exc:
        refuse_nul_deep(value)
    assert exc.value.type == NUL_TEXT_TYPE


class _ColumnBounded(BaseModel):
    code: column_text(4)
    note: column_text(4) | None = None


@pytest.mark.parametrize("field", ["code", "note"])
def test_column_text_takes_its_length_and_refuses_one_more_as_string_too_long(field):
    body = {"code": "ok", field: "\U0001d11e" * 4}
    assert getattr(_ColumnBounded(**body), field) == "\U0001d11e" * 4
    with pytest.raises(ValidationError) as exc:
        _ColumnBounded(**{**body, field: "x" * 5})
    assert exc.value.errors(include_input=False, include_url=False) == [
        {
            "type": "string_too_long",
            "loc": (field,),
            "msg": "String should have at most 4 characters",
            "ctx": {"max_length": 4},
        }
    ]


@pytest.mark.parametrize("field", ["code", "note"])
def test_column_text_refuses_a_nul_as_columntext_does(field):
    with pytest.raises(ValidationError) as exc:
        _ColumnBounded(**{"code": "ok", field: "a\x00"})
    errors = exc.value.errors(include_input=False, include_url=False)
    assert errors == [{"type": NUL_TEXT_TYPE, "loc": (field,), "msg": NUL_TEXT_MESSAGE}]


def test_the_walk_reads_column_text_as_refused_and_bounded():
    app = FastAPI()

    @app.post("/x")
    def x(body: _ColumnBounded) -> dict:
        return {}

    fields = request_text_fields(app)
    assert {k: (f.refused, f.max_length) for k, f in fields.items()} == {
        "_ColumnBounded.code": (True, 4),
        "_ColumnBounded.note": (True, 4),
    }


# The walk ------------------------------------------------------------------------------


class _Colour(str, enum.Enum):
    RED = "red"


class _Inner(BaseModel):
    label: str
    tags: list[ColumnText] = []


class _Body(BaseModel):
    title: ColumnText
    note: str | None = None
    words: list[str] = []
    labels: dict[str, int] = {}
    blob: Annotated[dict, AfterValidator(refuse_nul_deep)] = {}
    loose: dict = {}
    anything: Any = None
    colour: _Colour = _Colour.RED
    mode: Literal["a", "b"] = "a"
    ident: uuid.UUID | None = None
    inner: _Inner | None = None


def _app() -> FastAPI:
    app = FastAPI()

    @app.post("/things/{thing_id}")
    def create(
        thing_id: str,
        body: _Body,
        search: ColumnText | None = Query(None),
        free: str | None = Query(None),
    ) -> dict:
        return {}

    @app.get("/lookup")
    def lookup(
        name: Annotated[ColumnText, Query()],
        # FastAPI drops the validator of an `Annotated` alias written with a
        # `Query()` default: the walk sees what FastAPI runs.
        dropped: ColumnText = Query(),
    ) -> dict:
        return {"name": name, "dropped": dropped}

    @app.post("/upload")
    def upload(
        file: UploadFile,
        title: Annotated[ColumnText, Form()],
        caption: str | None = Form(None),
    ) -> dict:
        return {}

    return app


def test_the_walk_finds_every_string_leaf_and_whether_a_refusal_guards_it():
    fields = request_text_fields(_app())
    assert {key: (f.kind, f.refused) for key, f in fields.items()} == {
        "_Body.title": ("str", True),
        "_Body.note": ("str", False),
        "_Body.words[]": ("str", False),
        "_Body.labels{key}": ("str", False),
        "_Body.blob": ("any", True),
        "_Body.loose": ("any", False),
        "_Body.anything": ("any", False),
        "_Inner.label": ("str", False),
        "_Inner.tags[]": ("str", True),
        "POST /things/{thing_id} path thing_id": ("str", False),
        "POST /things/{thing_id} query search": ("str", True),
        "POST /things/{thing_id} query free": ("str", False),
        "GET /lookup query name": ("str", True),
        "GET /lookup query dropped": ("str", False),
        "POST /upload body file": ("other", False),
        "POST /upload body title": ("str", True),
        "POST /upload body caption": ("str", False),
    }
    assert fields["_Body.title"].routes == ("POST /things/{thing_id}",)


def test_what_the_walk_calls_refused_is_what_the_route_refuses():
    client = TestClient(_app())
    refused = client.get("/lookup", params={"name": "a\x00", "dropped": "ok"})
    assert refused.status_code == 422
    assert [(e["type"], e["loc"]) for e in refused.json()["detail"]] == [
        (NUL_TEXT_TYPE, ["query", "name"])
    ]
    # The leaf the walk reports as unguarded is not refused at run time either.
    passed = client.get("/lookup", params={"name": "ok", "dropped": "a\x00"})
    assert passed.status_code == 200
    assert passed.json() == {"name": "ok", "dropped": "a\x00"}


def _own_copy(value: str) -> str:
    # A service's private copy of the rule: it refuses a NUL too, with its own error.
    if "\x00" in value:
        raise ValueError("a private copy of the rule")
    return value


@pytest.mark.parametrize(
    "validator",
    [
        pytest.param(_own_copy, id="private-copy"),
        # The walk matches the validator's `func` by identity with `refuse_nul`, so a
        # `functools.partial` of it is another object: it refuses a NUL at run time but
        # the walk cannot tell, and reports the leaf unguarded.
        pytest.param(functools.partial(refuse_nul), id="partial-of-the-shared-function"),
        pytest.param(lambda value: refuse_nul(value), id="lambda-calling-the-shared-function"),
    ],
)
def test_a_validator_that_is_not_the_shared_refusal_is_reported_unguarded(validator):
    def leaf(func):
        model = create_model("_Own", text=(Annotated[str, AfterValidator(func)], ...))
        return _walked(model)["_Own.text"]

    # The control: the shared function itself is counted.
    assert leaf(refuse_nul).refused
    assert not leaf(validator).refused


class _Tuples(BaseModel):
    names: tuple[ColumnText, ...] = ()
    pair: tuple[str, int] = ("a", 1)


def test_a_tuple_is_the_leaves_of_its_element_types_and_nothing_for_its_ellipsis():
    app = FastAPI()

    @app.post("/x")
    def x(body: _Tuples) -> dict:
        return {}

    assert {key: (f.kind, f.refused) for key, f in request_text_fields(app).items()} == {
        "_Tuples.names[]": ("str", True),
        "_Tuples.pair[]": ("str", False),
    }


class _OtherIterables(BaseModel):
    seq: Sequence[ColumnText, ...] = ()
    dq: deque[ColumnText, ...] = deque()


def test_an_ellipsis_in_an_iterable_that_is_no_list_tuple_or_set_is_an_unguarded_leaf():
    """Only a list, tuple, set, or frozenset reads its Ellipsis as "the element type
    repeats". Any other iterable generic written with one keeps the Ellipsis as an
    argument, which the walk reports as a leaf of another kind that nothing refuses,
    so the leaf as a whole is unguarded although its named element type refuses."""
    app = FastAPI()

    @app.post("/x")
    def x(body: _OtherIterables) -> dict:
        return {}

    assert {key: (f.kind, f.refused) for key, f in request_text_fields(app).items()} == {
        "_OtherIterables.seq[]": ("other", False),
        "_OtherIterables.dq[]": ("other", False),
    }


def test_one_parameter_name_on_two_routes_is_two_leaves_each_with_its_own_guard():
    app = FastAPI()

    @app.get("/a")
    def a(q: ColumnText | None = Query(None)) -> dict:
        return {}

    @app.get("/b")
    def b(q: str | None = Query(None)) -> dict:
        return {}

    fields = request_text_fields(app)
    assert fields["GET /a query q"].refused
    assert not fields["GET /b query q"].refused


# What counts as a refusal -----------------------------------------------------------------


@pytest.mark.parametrize("value", [["a"], ["\x00"], {"k": "v"}, None, 5, b"a"], ids=repr)
def test_the_string_refusal_handed_anything_but_a_string_is_a_programming_error(value):
    # `"\x00" in ["a\x00"]` is False: a string refusal on a container would let every
    # NUL through, so it raises instead, on every value, NUL or not.
    with pytest.raises(TypeError) as exc:
        refuse_nul(value)
    assert str(exc.value) == (
        f"refuse_nul takes a str, not {type(value).__name__}; a container takes refuse_nul_deep"
    )


class _Spellings(BaseModel):
    shallow_list: Annotated[list[str], AfterValidator(refuse_nul)] = []
    shallow_dict: Annotated[dict, AfterValidator(refuse_nul)] = {}
    shallow_optional: Annotated[str | None, AfterValidator(refuse_nul)] = None
    serialized: Annotated[str, PlainSerializer(refuse_nul)] = ""
    before: Annotated[str, BeforeValidator(refuse_nul)] = ""
    plain: Annotated[str, PlainValidator(refuse_nul_deep)] = ""
    deep_list: Annotated[list[str], AfterValidator(refuse_nul_deep)] = []
    deep_str: Annotated[str, AfterValidator(refuse_nul_deep)] = ""
    string: Annotated[str, AfterValidator(refuse_nul)] = ""


def _spellings_app() -> FastAPI:
    app = FastAPI()

    @app.post("/spellings")
    def spellings(
        body: _Spellings,
        tags: Annotated[list[str], Query(), AfterValidator(refuse_nul)] = [],
        deep_tags: Annotated[list[str], Query(), AfterValidator(refuse_nul_deep)] = [],
    ) -> dict:
        return {}

    return app


def test_only_an_after_validator_of_the_right_refusal_counts():
    fields = request_text_fields(_spellings_app())
    assert {key: f.refused for key, f in fields.items()} == {
        "_Spellings.shallow_list[]": False,
        "_Spellings.shallow_dict": False,
        "_Spellings.shallow_optional": False,
        "_Spellings.serialized": False,
        "_Spellings.before": False,
        "_Spellings.plain": False,
        "_Spellings.deep_list[]": True,
        "_Spellings.deep_str": True,
        "_Spellings.string": True,
        "POST /spellings query tags[]": False,
        "POST /spellings query deep_tags[]": True,
    }


@pytest.mark.parametrize(
    ("body", "params", "status"),
    [
        # A NUL a serializer sits on is taken: a serializer validates nothing.
        ({"serialized": "a\x00"}, {}, 200),
        # The string refusal on a container, a list query parameter, or an optional
        # fails every request, NUL or not.
        ({"shallow_list": ["ok"]}, {}, 500),
        ({"shallow_dict": {"k": "ok"}}, {}, 500),
        ({"shallow_optional": None}, {}, 500),
        ({}, {"tags": ["ok"]}, 500),
        # Before the type check: a number sent to a string field is an unhandled
        # error, not the 422 of the type check.
        ({"before": 5}, {}, 500),
        # A plain validator replaces the type check: a number passes as a string.
        ({"plain": 5}, {}, 200),
        # The spellings that count refuse a NUL with the 422.
        ({"deep_list": ["ok", "a\x00"]}, {}, 422),
        ({"deep_str": "a\x00"}, {}, 422),
        ({"string": "a\x00"}, {}, 422),
        ({}, {"deep_tags": ["ok", "a\x00"]}, 422),
    ],
    ids=[
        "serializer",
        "string-refusal-on-list",
        "string-refusal-on-dict",
        "string-refusal-on-optional",
        "string-refusal-on-list-query",
        "before-validator",
        "plain-validator",
        "deep-list",
        "deep-str",
        "string",
        "deep-list-query",
    ],
)
def test_what_the_walk_does_not_count_does_not_refuse_at_run_time(body, params, status):
    client = TestClient(_spellings_app(), raise_server_exceptions=False)
    resp = client.post("/spellings", json=body, params=params)
    assert resp.status_code == status, resp.text
    if status == 422:
        assert [e["type"] for e in resp.json()["detail"]] == [NUL_TEXT_TYPE]


class _Either(BaseModel):
    # Pydantic takes a NUL through the member that does not refuse it.
    either: Union[ColumnText, str]  # noqa: UP007
    reversed: Union[str, ColumnText]  # noqa: UP007


def _shared_model_app() -> FastAPI:
    app = FastAPI()

    @app.post("/one")
    def one(body: _Either) -> dict:
        return {}

    @app.put("/two")
    def two(body: _Either) -> dict:
        return {}

    return app


def test_a_leaf_reached_once_refused_and_once_not_counts_as_unrefused():
    fields = request_text_fields(_shared_model_app())
    assert {key: (f.refused, f.routes) for key, f in fields.items()} == {
        "_Either.either": (False, ("POST /one", "PUT /two")),
        "_Either.reversed": (False, ("POST /one", "PUT /two")),
    }
    # The walk's answer is what the route does.
    client = TestClient(_shared_model_app())
    for path, method in (("/one", client.post), ("/two", client.put)):
        resp = method(path, json={"either": "a\x00", "reversed": "b\x00"})
        assert resp.status_code == 200, (path, resp.text)


class _GuardedFilters:
    def __init__(
        self,
        guarded: ColumnText | None = Query(None),
        free: str | None = Query(None),
    ) -> None:
        self.guarded = guarded
        self.free = free


class _DependencyBody(BaseModel):
    kept: ColumnText
    loose: str


def _with_body(payload: _DependencyBody) -> _DependencyBody:
    return payload


def _dependency_app() -> FastAPI:
    app = FastAPI()

    @app.post("/dep")
    def dep(
        filters: _GuardedFilters = Depends(),
        payload: _DependencyBody = Depends(_with_body),
    ) -> dict:
        return {"free": filters.free, "loose": payload.loose}

    return app


def test_the_walk_follows_a_dependency_class_and_function_into_their_parameters():
    fields = request_text_fields(_dependency_app())
    assert {key: f.refused for key, f in fields.items()} == {
        "POST /dep query guarded": True,
        "POST /dep query free": False,
        "_DependencyBody.kept": True,
        "_DependencyBody.loose": False,
    }
    client = TestClient(_dependency_app())
    taken = client.post("/dep", params={"free": "a\x00"}, json={"kept": "ok", "loose": "b\x00"})
    assert taken.status_code == 200
    assert taken.json() == {"free": "a\x00", "loose": "b\x00"}
    refused = client.post(
        "/dep", params={"guarded": "a\x00"}, json={"kept": "c\x00", "loose": "ok"}
    )
    assert refused.status_code == 422
    assert sorted((e["type"], tuple(e["loc"])) for e in refused.json()["detail"]) == [
        (NUL_TEXT_TYPE, ("body", "kept")),
        (NUL_TEXT_TYPE, ("query", "guarded")),
    ]


# Where FastAPI keeps the validator of `ColumnText` (measured at the pinned version): it
# drops it when `ColumnText` is the whole annotation and the default is a parameter
# object, required or not, and keeps it otherwise.
def _parameter_app() -> FastAPI:
    app = FastAPI()

    @app.get("/q-required")
    def q_required(x: ColumnText = Query()) -> dict:
        return {}

    @app.get("/q-default")
    def q_default(x: ColumnText = Query("abc")) -> dict:
        return {}

    @app.get("/path/{x}")
    def path(x: ColumnText = Path()) -> dict:
        return {}

    @app.post("/form-required")
    def form_required(x: ColumnText = Form()) -> dict:
        return {}

    @app.post("/body-embedded")
    def body_embedded(x: ColumnText = Body(embed=True)) -> dict:
        return {}

    @app.get("/q-union")
    def q_union(x: ColumnText | None = Query(None)) -> dict:
        return {}

    @app.get("/q-optional")
    def q_optional(x: Optional[ColumnText] = Query(None)) -> dict:  # noqa: UP045
        return {}

    @app.post("/form-union")
    def form_union(x: ColumnText | None = Form(None)) -> dict:
        return {}

    @app.get("/q-bare")
    def q_bare(x: ColumnText) -> dict:
        return {}

    @app.get("/path-bare/{x}")
    def path_bare(x: ColumnText) -> dict:
        return {}

    @app.get("/q-annotated")
    def q_annotated(x: Annotated[ColumnText, Query()]) -> dict:
        return {}

    @app.get("/path-annotated/{x}")
    def path_annotated(x: Annotated[ColumnText, Path()]) -> dict:
        return {}

    @app.post("/form-annotated")
    def form_annotated(x: Annotated[ColumnText, Form()]) -> dict:
        return {}

    @app.post("/body-annotated")
    def body_annotated(x: Annotated[ColumnText, Body(embed=True)]) -> dict:
        return {}

    return app


_PARAMETER_SPELLINGS = [
    # (key, how the NUL is sent, refused)
    ("GET /q-required query x", ("get", "/q-required", {"params": {"x": "a\x00"}}), False),
    ("GET /q-default query x", ("get", "/q-default", {"params": {"x": "a\x00"}}), False),
    ("GET /path/{x} path x", ("get", "/path/a%00", {}), False),
    ("POST /form-required body x", ("post", "/form-required", {"data": {"x": "a\x00"}}), False),
    ("POST /body-embedded body x", ("post", "/body-embedded", {"json": {"x": "a\x00"}}), False),
    ("GET /q-union query x", ("get", "/q-union", {"params": {"x": "a\x00"}}), True),
    ("GET /q-optional query x", ("get", "/q-optional", {"params": {"x": "a\x00"}}), True),
    ("POST /form-union body x", ("post", "/form-union", {"data": {"x": "a\x00"}}), True),
    ("GET /q-bare query x", ("get", "/q-bare", {"params": {"x": "a\x00"}}), True),
    ("GET /path-bare/{x} path x", ("get", "/path-bare/a%00", {}), True),
    ("GET /q-annotated query x", ("get", "/q-annotated", {"params": {"x": "a\x00"}}), True),
    ("GET /path-annotated/{x} path x", ("get", "/path-annotated/a%00", {}), True),
    ("POST /form-annotated body x", ("post", "/form-annotated", {"data": {"x": "a\x00"}}), True),
    ("POST /body-annotated body x", ("post", "/body-annotated", {"json": {"x": "a\x00"}}), True),
]


def test_the_parameter_spellings_cover_every_route():
    assert sorted(request_text_fields(_parameter_app())) == sorted(
        key for key, _, _ in _PARAMETER_SPELLINGS
    )


@pytest.mark.parametrize(
    ("key", "request_", "refused"),
    _PARAMETER_SPELLINGS,
    ids=[k for k, _, _ in _PARAMETER_SPELLINGS],
)
def test_fastapi_keeps_or_drops_the_validator_as_the_walk_says(key, request_, refused):
    app = _parameter_app()
    assert request_text_fields(app)[key].refused is refused
    method, url, kwargs = request_
    resp = getattr(TestClient(app), method)(url, **kwargs)
    if refused:
        assert resp.status_code == 422, resp.text
        assert [e["type"] for e in resp.json()["detail"]] == [NUL_TEXT_TYPE]
    else:
        assert resp.status_code == 200, resp.text


# The length bound the walk reads ---------------------------------------------------------


class _Bounded(BaseModel):
    plain: str = ""
    field: str = Field("", max_length=5)
    optional: ColumnText | None = Field(None, max_length=6)
    constrained: Annotated[str, StringConstraints(max_length=7)] = ""
    # Pydantic applies the items of one `Annotated` in order: the last bound wins.
    last_wins: Annotated[str, StringConstraints(max_length=7), Field(max_length=9)] = ""
    # An outer bound on a union is applied after the inner one, so it wins.
    outer_wins: Optional[Annotated[str, Field(max_length=4)]] = Field(None, max_length=8)  # noqa: UP045
    inner_only: Optional[Annotated[str, Field(max_length=4)]] = None  # noqa: UP045
    # A bound on a container bounds the container, never its elements.
    items: list[str] = Field([], max_length=2)
    bounded_items: list[Annotated[str, Field(max_length=3)]] = []
    keys: dict[Annotated[str, Field(max_length=2)], str] = {}


def _bounded_app() -> FastAPI:
    app = FastAPI()

    @app.post("/bounded")
    def bounded(
        body: _Bounded,
        q_default: ColumnText = Query("a", max_length=5),
        q_annotated: Annotated[ColumnText | None, Query(max_length=6)] = None,
        # FastAPI keeps the parameter's own bound and drops the alias's `Field`.
        q_dropped: Annotated[str, Field(max_length=3)] = Query("a", max_length=8),
    ) -> dict:
        return {}

    @app.post("/form")
    def form(
        title: Annotated[ColumnText, Form(max_length=5)],
        caption: str | None = Form(None),
    ) -> dict:
        return {}

    @app.get("/path/{name}")
    def path(name: Annotated[ColumnText, Path(max_length=4)]) -> dict:
        return {}

    return app


_BOUNDS = {
    "_Bounded.plain": None,
    "_Bounded.field": 5,
    "_Bounded.optional": 6,
    "_Bounded.constrained": 7,
    "_Bounded.last_wins": 9,
    "_Bounded.outer_wins": 8,
    "_Bounded.inner_only": 4,
    "_Bounded.items[]": None,
    "_Bounded.bounded_items[]": 3,
    "_Bounded.keys{key}": 2,
    "_Bounded.keys{value}": None,
    "POST /bounded query q_default": 5,
    "POST /bounded query q_annotated": 6,
    "POST /bounded query q_dropped": 8,
    "POST /form body title": 5,
    "POST /form body caption": None,
    "GET /path/{name} path name": 4,
}


def test_the_walk_reads_each_leafs_length_bound():
    fields = request_text_fields(_bounded_app())
    assert {key: f.max_length for key, f in fields.items()} == _BOUNDS


def _send(key: str, text: str) -> Any:
    """Send `text` as the one value of the leaf `key` of `_bounded_app`."""
    client = TestClient(_bounded_app())
    if key.startswith("POST /bounded query "):
        return client.post("/bounded", json={}, params={key.rsplit(" ", 1)[1]: text})
    if key.startswith("POST /form body "):
        data = {"title": "a", key.rsplit(" ", 1)[1]: text}
        return client.post("/form", data=data)
    if key.startswith("GET /path/"):
        return client.get(f"/path/{text}")
    field = key.split(".", 1)[1]
    if field.endswith("[]"):
        value: Any = [text]
    elif field.endswith("{key}"):
        value = {text: "v"}
    elif field.endswith("{value}"):
        value = {"k": text}
    else:
        value = text
    return client.post("/bounded", json={field.split("[")[0].split("{")[0]: value})


@pytest.mark.parametrize("key", sorted(_BOUNDS), ids=sorted(_BOUNDS))
def test_what_the_walk_reads_as_a_bound_is_what_the_route_enforces(key):
    """A value at the bound the walk reads passes and one character more is refused
    with `string_too_long`; a leaf the walk reads as unbounded takes 50 characters."""
    bound = _BOUNDS[key]
    if bound is None:
        assert _send(key, "x" * 50).status_code == 200
        return
    assert _send(key, "x" * bound).status_code == 200
    refused = _send(key, "x" * (bound + 1))
    assert refused.status_code == 422, refused.text
    # `string_too_long`, or `too_long` where the bound sits outside `ColumnText`'s
    # validator (`column_text` puts it inside).
    assert [e["type"][-8:] for e in refused.json()["detail"]] == ["too_long"]


class _Short(BaseModel):
    name: str = Field(max_length=3)


def _tight(q: str = Query("a", max_length=3)) -> str:
    return q


def _loose(q: str = Query("a", max_length=9)) -> str:
    return q


def _free(q: str = Query("a")) -> str:
    return q


def test_a_leaf_reached_with_two_bounds_takes_the_loosest_and_none_beats_any():
    app = FastAPI()

    @app.get("/a")
    def a(q: str = Query("a", max_length=3)) -> dict:
        return {}

    @app.get("/b")
    def b(x: str = Depends(_tight), y: str = Depends(_free)) -> dict:  # noqa: B008
        return {}

    @app.get("/c")
    def c(x: str = Depends(_tight), y: str = Depends(_loose)) -> dict:  # noqa: B008
        return {}

    @app.post("/d")
    def d(body: _Short) -> dict:
        return {}

    fields = request_text_fields(app)
    assert fields["GET /a query q"].max_length == 3
    assert fields["GET /b query q"].max_length is None
    assert fields["GET /c query q"].max_length == 9
    assert fields["_Short.name"].max_length == 3


# The classification check --------------------------------------------------------------


class _Base(DeclarativeBase):
    pass


class _Row(_Base):
    __tablename__ = "rows"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(10))
    label: Mapped[str] = mapped_column(String(20))
    notes: Mapped[str] = mapped_column(Text)


def _field(key: str, refused: bool, max_length: int | None = None, kind: str = "str") -> TextField:
    return TextField(
        key=key, kind=kind, refused=refused, routes=("POST /x",), max_length=max_length
    )


def test_a_complete_honest_classification_has_no_problems():
    fields = {
        "A.name": _field("A.name", True, 10),
        "A.shorter": _field("A.shorter", True, 3),
        "A.both": _field("A.both", True, 10),
        "A.notes": _field("A.notes", True),
        "A.filter": _field("A.filter", True),
        "A.sent": _field("A.sent", True),
        "A.handle": _field("A.handle", False, 20),
        "A.blob": _field("A.blob", True),
        "A.mode": _field("A.mode", False),
        "A.canvas": _field("A.canvas", False),
        "A.data": _field("A.data", False),
        "A.upload": _field("A.upload", False, kind="other"),
        "A.email": _field("A.email", False, kind="other"),
        "A.member": _field("A.member", False),
    }
    classification = {
        "A.name": written_to(_Row.name),
        "A.shorter": written_to(_Row.name, note="its own bound is shorter"),
        "A.both": written_to(_Row.label, _Row.name),
        "A.notes": written_to(_Row.notes),
        "A.filter": (COMPARED_WITH_TEXT, "compared with rows.name"),
        "A.sent": (FORWARDED_TEXT, "sent to another service"),
        "A.handle": written_to(_Row.label, kind=OWN_RULE, note="its pattern takes no NUL"),
        "A.blob": (JSONB_COLUMN, "a.blob"),
        "A.mode": (FIXED_SET, "MODES"),
        "A.canvas": (CANVAS, "canvas check"),
        "A.data": (JSON_COLUMN, "a.data"),
        # A leaf the walk reads no bound on: written only to a text column it needs
        # none; written to a varchar(n) one, its own rule's or set's bound stands in.
        "A.upload": written_to(_Row.notes, kind=OWN_RULE),
        "A.email": written_to(_Row.label, kind=OWN_RULE, held_to=20),
        "A.member": written_to(_Row.name, kind=FIXED_SET, held_to=10),
    }
    assert classification_problems(fields, classification) == []


def test_written_to_names_each_column_and_reads_its_length_from_the_model():
    assert written_to(_Row.name) == (TEXT_COLUMN, "rows.name", (_Row.name,))
    assert written_to(_Row.label, _Row.notes, note="and logged") == (
        TEXT_COLUMN,
        "rows.label, rows.notes; and logged",
        (_Row.label, _Row.notes),
    )
    assert written_to(_Row.name, kind=OWN_RULE)[0] == OWN_RULE
    assert written_to(_Row.name, kind=FIXED_SET, held_to=4) == (
        FIXED_SET,
        "rows.name",
        (_Row.name,),
        4,
    )
    with pytest.raises(TypeError, match="held_to is for a 'own rule' or 'fixed set' leaf"):
        written_to(_Row.name, held_to=4)
    assert [column_length(c) for c in (_Row.name, _Row.label, _Row.notes)] == [10, 20, None]
    assert column_length(_Row.__table__.c.name) == 10
    with pytest.raises(TypeError):
        written_to()


_CLASSES = (
    "the classes are 'canvas', 'compared with a text column', 'encrypted or hashed', "
    "'file', 'fixed set', \"forwarded to another service's text column\", 'json column', "
    "'jsonb column', 'not stored', 'own rule', 'reaches a text column through a driver', "
    "'text column'"
)
_TO_REFUSE = (
    "a leaf of class 'compared with a text column', \"forwarded to another service's text "
    "column\", 'jsonb column', 'reaches a text column through a driver', 'text column' is "
    "refused by the ColumnText type when it is a str, by AfterValidator(refuse_nul_deep) "
    "when it is any other type"
)
_TO_BOUND = (
    "Field(max_length=...) on a body field, Query(max_length=...), Path(...), or Form(...) "
    "on a parameter"
)


def test_every_kind_of_problem_names_the_key():
    fields = {
        "A.new": _field("A.new", False),
        "A.name": _field("A.name", False, 10),
        "A.blob": _field("A.blob", False),
        "A.drv": _field("A.drv", False),
        "A.odd": _field("A.odd", True),
        "A.blank": _field("A.blank", True),
        "A.nameless": _field("A.nameless", True, 10),
        "A.unbounded": _field("A.unbounded", True),
        "A.loose": _field("A.loose", True, 11),
        "A.loose_of_two": _field("A.loose_of_two", True, 20),
        "A.own": _field("A.own", False),
        "A.upload": _field("A.upload", False, kind="other"),
        "A.held": _field("A.held", False, 5),
    }
    classification = {
        "A.name": written_to(_Row.name),
        "A.blob": (JSONB_COLUMN, "a.blob"),
        "A.drv": (THROUGH_A_DRIVER, "run kwargs"),
        "A.odd": ("free text", "why"),
        "A.blank": (TEXT_COLUMN, " "),
        "A.gone": (FIXED_SET, "MODES"),
        "A.nameless": (TEXT_COLUMN, "rows.name"),
        "A.unbounded": written_to(_Row.name),
        "A.loose": written_to(_Row.name),
        "A.loose_of_two": written_to(_Row.label, _Row.name),
        "A.own": written_to(_Row.label, kind=OWN_RULE),
        "A.upload": written_to(_Row.label, kind=OWN_RULE),
        "A.held": written_to(_Row.label, kind=OWN_RULE, held_to=21),
    }
    assert classification_problems(fields, classification) == [
        "A.held is held to 21 characters by its own rule or set, written to rows.label "
        "varchar(20): hold it to 20",
        "A.loose takes 11 characters, written to rows.name varchar(10): lower its max_length to 10",
        "A.loose_of_two takes 20 characters, written to rows.name varchar(10): lower its "
        "max_length to 10",
        "classified but not found: A.gone",
        "no NUL refusal guards A.blob, classified 'jsonb column' (a.blob): " + _TO_REFUSE,
        f"no NUL refusal guards A.drv, classified {THROUGH_A_DRIVER!r} (run kwargs): " + _TO_REFUSE,
        "no NUL refusal guards A.name, classified 'text column' (rows.name): " + _TO_REFUSE,
        "no column named for A.nameless, classified 'text column' (rows.name): classify it "
        "as written_to(Model.column, ...) naming each column a route writes it to, or as "
        "'compared with a text column' or \"forwarded to another service's text column\" "
        "when no route here writes it",
        "no length bound guards A.own, written to rows.label varchar(20): give it "
        f"max_length=20 ({_TO_BOUND})",
        "no length bound guards A.unbounded, written to rows.name varchar(10): give it "
        f"max_length=10 ({_TO_BOUND})",
        "no length bound the walk can read guards A.upload, a leaf of kind 'other' written "
        "to rows.label varchar(20)",
        "no reason given: A.blank",
        "unclassified: A.new (POST /x): add it to CLASSIFICATION in the service's "
        "tests/test_request_text_nul.py as (class, reason), or written_to(Model.column, "
        f"...) when a route writes it to a column; {_CLASSES}; {_TO_REFUSE}",
        f"unknown class 'free text': A.odd: {_CLASSES}",
    ]


@pytest.mark.parametrize(
    ("max_length", "problem"),
    [(None, True), (11, True), (10, False), (9, False), (1, False)],
    ids=["none", "one-over", "equal", "one-under", "far-under"],
)
def test_a_bound_on_either_side_of_the_column_length(max_length, problem):
    fields = {"A.name": _field("A.name", True, max_length)}
    found = classification_problems(fields, {"A.name": written_to(_Row.name)})
    assert bool(found) is problem, found


def test_a_text_column_asks_for_no_length_bound():
    fields = {"A.notes": _field("A.notes", True)}
    assert classification_problems(fields, {"A.notes": written_to(_Row.notes)}) == []


@pytest.mark.parametrize(
    ("held_to", "walk", "problem"),
    [(11, None, True), (10, None, False), (9, None, False), (10, 50, False), (11, 5, True)],
    ids=["one-over", "equal", "one-under", "stands-for-a-looser-walk", "over-a-tighter-walk"],
)
def test_held_to_stands_for_the_leaf_s_bound_on_either_side_of_the_column(held_to, walk, problem):
    fields = {"A.member": _field("A.member", False, walk)}
    entry = written_to(_Row.name, kind=FIXED_SET, held_to=held_to)
    found = classification_problems(fields, {"A.member": entry})
    assert bool(found) is problem, found


def test_a_leaf_of_any_kind_written_only_to_text_columns_asks_for_no_bound():
    fields = {"A.upload": _field("A.upload", False, kind="other")}
    entry = written_to(_Row.notes, kind=OWN_RULE)
    assert classification_problems(fields, {"A.upload": entry}) == []


# The column coverage check (#1803) -------------------------------------------------------


class _CoverBase(DeclarativeBase):
    pass


class _Mode(enum.Enum):
    ON = "on"


class _Covered(_CoverBase):
    __tablename__ = "covered"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    named: Mapped[str] = mapped_column(String(10))
    named_twice: Mapped[str] = mapped_column(String(10))
    exempt: Mapped[str] = mapped_column(String(64))
    both: Mapped[str] = mapped_column(String(20))
    neither: Mapped[str] = mapped_column(String(30))
    notes: Mapped[str] = mapped_column(Text)
    unsized: Mapped[str] = mapped_column(String())
    mode: Mapped[_Mode] = mapped_column(Enum(_Mode))


_COVERING = {
    "A.named": written_to(_Covered.named),
    "A.first": written_to(_Covered.named_twice),
    "A.second": written_to(_Covered.named_twice, _Covered.notes),
    "A.both": written_to(_Covered.both, kind=OWN_RULE),
    "A.filter": (COMPARED_WITH_TEXT, "covered.neither"),
}


def test_every_string_column_named_or_exempt_has_no_problems():
    classification = {**_COVERING, "A.neither": written_to(_Covered.neither)}
    exemptions = {"covered.exempt": "a hash the service computes"}
    assert column_coverage_problems(_CoverBase.metadata, classification, exemptions) == []


_TO_COVER = (
    "classify each request string a route writes to it as written_to(<Model>.<column>, "
    "...) in CLASSIFICATION, or, when no request string reaches it, add it to "
    "COLUMN_EXEMPTIONS in the service's tests/test_request_text_nul.py with the reason "
    "(set by the server, a hash, a name from the caller's token, an id)"
)


def test_every_kind_of_coverage_problem_names_the_column():
    exemptions = {
        "covered.exempt": " ",
        "covered.both": "set by the server",
        "covered.notes": "a text column",
        "covered.gone": "a column that was dropped",
    }
    assert column_coverage_problems(_CoverBase.metadata, _COVERING, exemptions) == [
        "covered.both varchar(20) is exempt but written_to by A.both: remove it from "
        "COLUMN_EXEMPTIONS",
        "exempt but no String(n) column of the models: covered.gone: remove it from "
        "COLUMN_EXEMPTIONS",
        "exempt but no String(n) column of the models: covered.notes: remove it from "
        "COLUMN_EXEMPTIONS",
        "exempt with no reason: covered.exempt",
        "no request string is classified as written to covered.neither varchar(30): " + _TO_COVER,
    ]


def test_a_leaf_classified_away_from_its_only_column_leaves_the_column_named_by_none():
    """The reviewer's experiment on cabling's ConnectionCreate.connection_type, in
    small: the leaf pointed at a text column, or called compared, leaves its real
    varchar column named by no entry."""
    exemptions = {"covered.exempt": "a hash", "covered.neither": "set by the server"}
    assert column_coverage_problems(_CoverBase.metadata, _COVERING, exemptions) == []
    for wrong in (written_to(_Covered.notes), (COMPARED_WITH_TEXT, "covered.named")):
        found = column_coverage_problems(
            _CoverBase.metadata, {**_COVERING, "A.named": wrong}, exemptions
        )
        assert found == [
            "no request string is classified as written to covered.named varchar(10): " + _TO_COVER
        ]


# What the walk's max_length cannot see (#1803) --------------------------------------------


def _walked(model: type[BaseModel]) -> dict[str, TextField]:
    def m(body):  # noqa: ANN001, ANN202
        return {}

    # The module defers its annotations, so the model is set as an object.
    m.__annotations__ = {"body": model}
    app = FastAPI()
    app.post("/m")(m)
    return request_text_fields(app)


def _longest_taken(model: type[BaseModel], field: str, base: dict | None = None) -> int:
    longest = -1
    for n in range(0, 80):
        try:
            model(**{**(base or {}), field: "x" * n})
        except ValidationError:
            break
        longest = n
    return longest


# A bound inside a type that also holds a validator is applied by that type; one
# outside it applies too, so pydantic enforces the tighter of the two.
_Bounded5 = Annotated[str, Field(max_length=5), AfterValidator(refuse_nul)]


class _Looser(BaseModel):
    alias: Annotated[_Bounded5, Field(max_length=50)] = "x"
    default: Annotated[ColumnText, Field(max_length=40)] = Field(default="x", max_length=4)
    optional: Annotated[Optional[column_text(5)], Field(max_length=30)] = None  # noqa: UP045


def test_the_walk_reads_a_looser_bound_than_pydantic_enforces_where_two_apply():
    """Pydantic enforces both bounds; the walk reads the outer or later one. The
    reading is looser, so the check can only ask for a bound already held."""
    fields = _walked(_Looser)
    assert [fields[f"_Looser.{n}"].max_length for n in ("alias", "default", "optional")] == [
        50,
        40,
        30,
    ]
    assert [_longest_taken(_Looser, n) for n in ("alias", "default", "optional")] == [5, 4, 5]


class _Skipped(BaseModel):
    plain: Annotated[str, Field(max_length=5), PlainValidator(lambda v: v)] = "x"
    wrap: Annotated[str, Field(max_length=5), WrapValidator(lambda v, handler: v)] = "x"
    wrapped: Annotated[str, Field(max_length=5)] = "x"

    @field_validator("wrapped", mode="wrap")
    @classmethod
    def _skip(cls, value: Any, handler: Any) -> Any:
        return value


def test_the_walk_reads_a_bound_a_later_plain_or_wrap_validator_never_runs():
    fields = _walked(_Skipped)
    assert [fields[f"_Skipped.{n}"].max_length for n in ("plain", "wrap", "wrapped")] == [5, 5, 5]
    assert [_longest_taken(_Skipped, n) for n in ("plain", "wrap", "wrapped")] == [79, 79, 79]


class _Lengthened(BaseModel):
    padded: Annotated[str, Field(max_length=5), AfterValidator(lambda v: v + "!!!!")] = "x"


def test_the_walk_reads_the_bound_before_an_after_validator_that_lengthens_the_value():
    assert _walked(_Lengthened)["_Lengthened.padded"].max_length == 5
    assert len(_Lengthened(padded="x" * 5).padded) == 9


# Lazily validated iterables and the collections that carry a refusal (#1817) ---------------

# Pydantic validates the elements of these only as the route iterates them.
_LAZY_TYPES = {
    "abc-iterable": lambda e: collections.abc.Iterable[e],
    "typing-iterable": lambda e: typing.Iterable[e],  # noqa: UP006
    "abc-generator": lambda e: collections.abc.Generator[e, None, None],
    "typing-generator": lambda e: typing.Generator[e, None, None],  # noqa: UP006
}
# Pydantic builds no model with these unless arbitrary types are allowed, and then it
# checks only that the value is an instance.
_UNBUILT_LAZY_TYPES = {
    "abc-iterator": lambda e: collections.abc.Iterator[e],
    "typing-iterator": lambda e: typing.Iterator[e],  # noqa: UP006
    "abc-async-iterable": lambda e: collections.abc.AsyncIterable[e],
    "typing-async-iterable": lambda e: typing.AsyncIterable[e],  # noqa: UP006
    "abc-async-iterator": lambda e: collections.abc.AsyncIterator[e],
    "typing-async-iterator": lambda e: typing.AsyncIterator[e],  # noqa: UP006
    "abc-async-generator": lambda e: collections.abc.AsyncGenerator[e, None],
    "typing-async-generator": lambda e: typing.AsyncGenerator[e, None],  # noqa: UP006
}
# Containers outside the walk's allowlist: pydantic builds no model with them unless
# arbitrary types are allowed, and then checks only that the value is an instance (a
# JSON list is one), so a refusal on the element type never runs.
_UNLISTED_TYPES = {
    "abc-collection": lambda e: collections.abc.Collection[e],
    "typing-collection": lambda e: typing.Collection[e],  # noqa: UP006
    "abc-reversible": lambda e: collections.abc.Reversible[e],
    "typing-reversible": lambda e: typing.Reversible[e],  # noqa: UP006
    "abc-container": lambda e: collections.abc.Container[e],
    "typing-container": lambda e: typing.Container[e],  # noqa: UP006
}
# Pydantic validates the elements of these as it builds the model: the walk's
# allowlist of collections, each spelled both ways where typing has a spelling.
_EAGER_TYPES = {
    "list": lambda e: list[e],
    "tuple": lambda e: tuple[e, ...],
    "set": lambda e: set[e],
    "frozenset": lambda e: frozenset[e],
    "deque": lambda e: deque[e],
    "typing-deque": lambda e: typing.Deque[e],  # noqa: UP006
    "sequence": lambda e: collections.abc.Sequence[e],
    "typing-sequence": lambda e: typing.Sequence[e],  # noqa: UP006
    "mutable-sequence": lambda e: collections.abc.MutableSequence[e],
    "abstract-set": lambda e: collections.abc.Set[e],
    "typing-abstract-set": lambda e: typing.AbstractSet[e],  # noqa: UP006
    "mutable-set": lambda e: collections.abc.MutableSet[e],
}
# Where the refusal (and the bound, where there is one) sits: (the field type built
# around an iterable `of`, the bound the walk reads on an eagerly validated one).
_PLACEMENTS = {
    "element-columntext": (lambda of: of(ColumnText), None),
    "element-column-text": (lambda of: of(column_text(5)), 5),
    "container-deep": (lambda of: Annotated[of(str), AfterValidator(refuse_nul_deep)], None),
    "both": (lambda of: Annotated[of(column_text(5)), AfterValidator(refuse_nul_deep)], 5),
}


def _cases(table: dict) -> list:
    return [
        pytest.param(of, placement, id=f"{name}-{placement}")
        for name, of in table.items()
        for placement in _PLACEMENTS
    ]


def _names_model(of: Any, placement: str, **config: Any) -> type[BaseModel]:
    return _model_of(_PLACEMENTS[placement][0](of), **config)


def _model_of(annotation: Any, **config: Any) -> type[BaseModel]:
    return create_model("_Names", names=(annotation, ...), __config__=ConfigDict(**config))


def _verdicts(fields: dict[str, TextField]) -> dict[str, tuple]:
    return {k: (f.kind, f.refused, f.max_length) for k, f in fields.items()}


@pytest.mark.parametrize(("of", "placement"), _cases(_LAZY_TYPES))
def test_a_leaf_reached_through_a_lazily_validated_iterable_is_unguarded_and_unbounded(
    of, placement
):
    assert _verdicts(_walked(_names_model(of, placement))) == {
        "_Names.names[]": ("str", False, None)
    }


_UNBUILT = {**_UNBUILT_LAZY_TYPES, **_UNLISTED_TYPES}


@pytest.mark.parametrize("of", _UNBUILT.values(), ids=list(_UNBUILT))
def test_an_iterator_an_async_iterable_or_an_unlisted_container_builds_no_model_by_default(of):
    with pytest.raises(PydanticSchemaGenerationError):
        _names_model(of, "element-columntext")


@pytest.mark.parametrize(("of", "placement"), _cases(_UNBUILT))
def test_with_arbitrary_types_an_iterator_or_unlisted_container_leaf_is_unguarded_and_unbounded(
    of, placement
):
    assert _verdicts(_walked(_names_model(of, placement, arbitrary_types_allowed=True))) == {
        "_Names.names[]": ("str", False, None)
    }


@pytest.mark.parametrize(("of", "placement"), _cases(_EAGER_TYPES))
def test_an_eagerly_validated_container_keeps_the_refusal_and_bound_of_its_elements(of, placement):
    assert _verdicts(_walked(_names_model(of, placement))) == {
        "_Names.names[]": ("str", True, _PLACEMENTS[placement][1])
    }


def _listed(value: Any) -> list:
    if isinstance(value, collections.abc.Mapping):
        return list(value.items())
    if isinstance(value, (str, SecretStr)) or dataclasses.is_dataclass(value):
        return [value]
    return list(value)


def _texts(value: Any) -> list[str]:
    """Every string the route can read in `value`, a secret's included."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, SecretStr):
        return [value.get_secret_value()]
    if dataclasses.is_dataclass(value):
        return [t for f in dataclasses.fields(value) for t in _texts(getattr(value, f.name))]
    if isinstance(value, collections.abc.Mapping):
        return [t for k, v in value.items() for t in _texts(k) + _texts(v)]
    if isinstance(value, collections.abc.Iterable):
        return [t for v in value for t in _texts(v)]
    return []


def _names_app(model: type[BaseModel]) -> FastAPI:
    def names(body):  # noqa: ANN001, ANN202
        items = _listed(body.names)
        shown = repr(items)
        return {"names": shown, "nul": any("\x00" in t for t in _texts(items))}

    names.__annotations__ = {"body": model}
    app = FastAPI()
    app.post("/names")(names)
    return app


def _items_of(resp: Any, kind: str) -> list:
    """The 422 items of type `kind` in `resp`, none for any other answer."""
    if resp.status_code != 422:
        return []
    return [e for e in resp.json()["detail"] if e["type"] == kind]


def _post(app: FastAPI, payload: Any) -> Any:
    return TestClient(app, raise_server_exceptions=False).post("/names", json={"names": payload})


_LAZY_ROUTE_CASES = _cases(_LAZY_TYPES)


@pytest.mark.parametrize(("of", "placement"), _LAZY_ROUTE_CASES + _cases(_EAGER_TYPES))
def test_a_route_refuses_a_nul_with_the_422_exactly_where_the_walk_says_refused(of, placement):
    """Through a route that iterates the field: an eagerly validated container answers
    the 422 at the element or at the field, and a lazily validated one never answers a
    `text_holds_nul` item, so the walk reads it unguarded."""
    app = _names_app(_names_model(of, placement))
    refused = request_text_fields(app)["_Names.names[]"].refused
    resp = _post(app, ["ok", "a\x00"])
    if refused:
        assert resp.status_code == 422, resp.text
        # A refusal on the container locates at the field, one on the element at it.
        loc = ["body", "names"] if placement == "container-deep" else ["body", "names", 1]
        assert [(e["type"], e["loc"]) for e in resp.json()["detail"]] == [(NUL_TEXT_TYPE, loc)]
    else:
        assert _items_of(resp, NUL_TEXT_TYPE) == [], resp.text


def test_today_a_column_text_element_of_an_iterable_answers_500_as_the_route_iterates_it():
    """Documents pydantic's current behaviour, not a promise: the refusal raises inside
    the route, outside the validation handler. A pydantic that validated the elements
    before the route ran would answer the 422, an improvement this test would flag."""
    app = _names_app(_model_of(Iterable[ColumnText]))
    assert _post(app, ["ok", "a\x00"]).status_code == 500


def test_today_the_deep_refusal_on_an_iterable_passes_a_nul_to_the_route():
    """Documents pydantic's current behaviour, not a promise: `refuse_nul_deep` sees the
    validating iterator, not its elements. A stricter pydantic would be an improvement
    this test would flag."""
    app = _names_app(_model_of(Annotated[Iterable[str], AfterValidator(refuse_nul_deep)]))
    resp = _post(app, ["ok", "a\x00"])
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"names": repr(["ok", "a\x00"]), "nul": True}


@pytest.mark.parametrize(
    ("of", "placement"),
    [
        c
        for c in _LAZY_ROUTE_CASES + _cases(_EAGER_TYPES)
        if c.values[1] in ("element-column-text", "both")
    ],
)
def test_a_route_refuses_an_over_long_element_with_the_422_exactly_where_the_walk_reads_a_bound(
    of, placement
):
    app = _names_app(_names_model(of, placement))
    bound = request_text_fields(app)["_Names.names[]"].max_length
    assert _post(app, ["x" * 5]).status_code == 200
    resp = _post(app, ["x" * 6])
    if bound is None:
        assert _items_of(resp, "string_too_long") == [], resp.text
    else:
        assert bound == 5
        assert resp.status_code == 422, resp.text
        assert [e["type"] for e in resp.json()["detail"]] == ["string_too_long"]


def test_today_an_over_long_element_of_an_iterable_answers_500_as_the_route_iterates_it():
    """Documents pydantic's current behaviour, not a promise (see the NUL case above)."""
    app = _names_app(_model_of(Iterable[column_text(5)]))
    assert _post(app, ["x" * 6]).status_code == 500


@pytest.mark.parametrize(
    "of", _UNLISTED_TYPES.values(), ids=[f"{n}-element-columntext" for n in _UNLISTED_TYPES]
)
def test_an_unlisted_container_passes_a_nul_in_a_column_text_element_to_the_route(of):
    """Pydantic checks only that the JSON list is an instance, so the element's refusal
    never runs and the NUL reaches the route: the walk reads the leaf unguarded."""
    app = _names_app(_names_model(of, "element-columntext", arbitrary_types_allowed=True))
    assert not request_text_fields(app)["_Names.names[]"].refused
    resp = _post(app, ["ok", "a\x00"])
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"names": repr(["ok", "a\x00"]), "nul": True}


# The mappings of the allowlist, through a route: (the mapping built on a key type and
# a value type, or on a key type alone for a Counter).
_EAGER_MAPPING_TYPES = {
    "dict": lambda k, v: dict[k, v],
    "typing-dict": lambda k, v: typing.Dict[k, v],  # noqa: UP006
    "mapping": lambda k, v: collections.abc.Mapping[k, v],
    "typing-mapping": lambda k, v: typing.Mapping[k, v],  # noqa: UP006
    "mutable-mapping": lambda k, v: collections.abc.MutableMapping[k, v],
    "ordered-dict": lambda k, v: collections.OrderedDict[k, v],
    "typing-ordered-dict": lambda k, v: typing.OrderedDict[k, v],  # noqa: UP006
    "defaultdict": lambda k, v: collections.defaultdict[k, v],
    "typing-default-dict": lambda k, v: typing.DefaultDict[k, v],  # noqa: UP006
    "counter": lambda k, v: collections.Counter[k],
    "typing-counter": lambda k, v: typing.Counter[k],  # noqa: UP006
}
_NUL = "a\x00"
# (the field type around a mapping `of`, the leaf, its verdict, the payload, the loc of
# the 422 item). A value of `list[ColumnText]`: pydantic builds no `defaultdict` whose
# value type is an `Annotated` string, since it cannot pick the default factory.
_MAPPING_PLACEMENTS = {
    "key-columntext": (
        lambda of: of(ColumnText, int),
        "{key}",
        ("str", True, None),
        {_NUL: 1},
        ["body", "names", _NUL, "[key]"],
    ),
    "key-column-text": (
        lambda of: of(column_text(5), int),
        "{key}",
        ("str", True, 5),
        {"x" * 6: 1},
        ["body", "names", "x" * 6, "[key]"],
    ),
    "value-element": (
        lambda of: of(str, list[ColumnText]),
        "{value}[]",
        ("str", True, None),
        {"k": [_NUL]},
        ["body", "names", "k", 0],
    ),
    "container-deep": (
        lambda of: Annotated[of(str, int), AfterValidator(refuse_nul_deep)],
        "{key}",
        ("str", True, None),
        {_NUL: 1},
        ["body", "names"],
    ),
}


def _mapping_cases() -> list:
    return [
        pytest.param(of, placement, id=f"{name}-{placement}")
        for name, of in _EAGER_MAPPING_TYPES.items()
        for placement in _MAPPING_PLACEMENTS
        if not (name.endswith("counter") and placement == "value-element")
    ]


@pytest.mark.parametrize(("of", "placement"), _mapping_cases())
def test_an_eagerly_validated_mapping_keeps_its_refusal_and_bound_and_a_route_answers_the_422(
    of, placement
):
    build, leaf, verdict, payload, loc = _MAPPING_PLACEMENTS[placement]
    app = _names_app(_model_of(build(of)))
    assert _verdicts(request_text_fields(app))[f"_Names.names{leaf}"] == verdict
    resp = _post(app, payload)
    assert resp.status_code == 422, resp.text
    kind = NUL_TEXT_TYPE if verdict[2] is None else "string_too_long"
    assert [(e["type"], e["loc"]) for e in resp.json()["detail"]] == [(kind, loc)]


_UNLISTED_MAPPING_TYPES = {
    "chain-map": lambda k, v: collections.ChainMap[k, v],
    "user-dict": lambda k, v: collections.UserDict[k, v],
    "mapping-proxy": lambda k, v: types.MappingProxyType[k, v],
}


@pytest.mark.parametrize("of", _UNLISTED_MAPPING_TYPES.values(), ids=list(_UNLISTED_MAPPING_TYPES))
def test_a_mapping_outside_the_allowlist_leaves_its_keys_and_values_unguarded_and_unbounded(of):
    """Pydantic builds no model with these unless arbitrary types are allowed, and then
    checks only that the value is an instance: a refusal on the key or value type never
    runs, and the deep refusal sees only what the instance holds."""
    with pytest.raises(PydanticSchemaGenerationError):
        _model_of(of(ColumnText, ColumnText))
    model = _model_of(of(column_text(5), column_text(5)), arbitrary_types_allowed=True)
    assert _verdicts(_walked(model)) == {
        "_Names.names{key}": ("str", False, None),
        "_Names.names{value}": ("str", False, None),
    }


_DEEP = AfterValidator(refuse_nul_deep)
# Each class written bare under `refuse_nul_deep` (the walk reads it as holding `Any`):
# (the class, whether pydantic builds a model with it only under arbitrary types, the
# walk's verdict by leaf, the payload with a NUL).
_BARE_FORMS = {
    "abc-iterable": (collections.abc.Iterable, False, {"[]": ("any", False, None)}, [_NUL]),
    "typing-iterable": (typing.Iterable, False, {"[]": ("any", False, None)}, [_NUL]),  # noqa: UP006
    "abc-generator": (collections.abc.Generator, False, {"[]": ("any", False, None)}, [_NUL]),
    "typing-generator": (typing.Generator, False, {"[]": ("any", False, None)}, [_NUL]),  # noqa: UP006
    "abc-iterator": (collections.abc.Iterator, True, {"[]": ("any", False, None)}, [_NUL]),
    "typing-iterator": (typing.Iterator, True, {"[]": ("any", False, None)}, [_NUL]),  # noqa: UP006
    "abc-async-iterable": (
        collections.abc.AsyncIterable,
        True,
        {"[]": ("any", False, None)},
        [_NUL],
    ),
    "typing-async-iterable": (typing.AsyncIterable, True, {"[]": ("any", False, None)}, [_NUL]),  # noqa: UP006
    "abc-async-iterator": (
        collections.abc.AsyncIterator,
        True,
        {"[]": ("any", False, None)},
        [_NUL],
    ),
    "typing-async-iterator": (typing.AsyncIterator, True, {"[]": ("any", False, None)}, [_NUL]),  # noqa: UP006
    "abc-async-generator": (
        collections.abc.AsyncGenerator,
        True,
        {"[]": ("any", False, None)},
        [_NUL],
    ),
    "typing-async-generator": (typing.AsyncGenerator, True, {"[]": ("any", False, None)}, [_NUL]),  # noqa: UP006
    "abc-collection": (collections.abc.Collection, True, {"[]": ("any", False, None)}, [_NUL]),
    "abc-reversible": (collections.abc.Reversible, True, {"[]": ("any", False, None)}, [_NUL]),
    "abc-container": (collections.abc.Container, True, {"[]": ("any", False, None)}, [_NUL]),
    "deque": (deque, False, {"[]": ("any", True, None)}, [_NUL]),
    "abc-sequence": (collections.abc.Sequence, False, {"[]": ("any", True, None)}, [_NUL]),
    "abc-mutable-sequence": (
        collections.abc.MutableSequence,
        False,
        {"[]": ("any", True, None)},
        [_NUL],
    ),
    "abc-set": (collections.abc.Set, False, {"[]": ("any", True, None)}, [_NUL]),
    "abc-mutable-set": (collections.abc.MutableSet, False, {"[]": ("any", True, None)}, [_NUL]),
    "abc-mapping": (
        collections.abc.Mapping,
        False,
        {"{key}": ("any", True, None), "{value}": ("any", True, None)},
        {_NUL: _NUL},
    ),
    "abc-mutable-mapping": (
        collections.abc.MutableMapping,
        False,
        {"{key}": ("any", True, None), "{value}": ("any", True, None)},
        {_NUL: _NUL},
    ),
    "ordered-dict": (
        collections.OrderedDict,
        False,
        {"{key}": ("any", True, None), "{value}": ("any", True, None)},
        {_NUL: _NUL},
    ),
    "counter": (
        collections.Counter,
        False,
        {"{key}": ("any", True, None), "{value}": ("any", True, None)},
        {_NUL: 1},
    ),
}


@pytest.mark.parametrize("form", _BARE_FORMS.values(), ids=list(_BARE_FORMS))
def test_a_bare_collection_class_reads_as_holding_any_and_a_route_agrees(form):
    """A class written with no arguments has no origin: the walk tests the class itself,
    as pydantic reads it as holding `Any`. A lazily validated or unlisted one leaves its
    leaves unguarded under `refuse_nul_deep`, and the route never answers its refusal;
    an allowlisted one keeps the refusal, and the route answers the 422 at the field."""
    cls, arbitrary, verdict, payload = form
    if arbitrary:
        with pytest.raises(PydanticSchemaGenerationError):
            _model_of(Annotated[cls, _DEEP])
    app = _names_app(_model_of(Annotated[cls, _DEEP], arbitrary_types_allowed=arbitrary))
    assert _verdicts(request_text_fields(app)) == {
        f"_Names.names{leaf}": leaf_verdict for leaf, leaf_verdict in verdict.items()
    }
    resp = _post(app, payload)
    if any(refused for _, refused, _ in verdict.values()):
        assert [(e["type"], e["loc"]) for e in resp.json()["detail"]] == [
            (NUL_TEXT_TYPE, ["body", "names"])
        ]
    elif not arbitrary:
        # Iterable and Generator: the deep refusal sees the iterator and passes the NUL.
        assert resp.status_code == 200, resp.text
        assert resp.json() == {"names": repr([_NUL]), "nul": True}


@dataclasses.dataclass
class _PlainData:
    s: str


@pydantic.dataclasses.dataclass
class _PydanticData:
    s: str


class _LazyDict(typing.TypedDict):
    b: Iterable[str]


type _GenericIterable[X] = Iterable[X]
# A leaf of a kind the walk does not know is never refused, whatever refusal sits above
# it: (the field type, the payload with a NUL, the leaf's key). In each, the NUL passes
# `refuse_nul_deep` and reaches the route.
_OTHER_UNDER_DEEP = {
    "dataclass": (Annotated[_PlainData, _DEEP], {"s": _NUL}, "_Names.names"),
    "pydantic-dataclass": (Annotated[_PydanticData, _DEEP], {"s": _NUL}, "_Names.names"),
    "list-of-dataclass": (Annotated[list[_PlainData], _DEEP], [{"s": _NUL}], "_Names.names[]"),
    "secret-str": (Annotated[SecretStr, _DEEP], _NUL, "_Names.names"),
    "list-of-secret-str": (Annotated[list[SecretStr], _DEEP], [_NUL], "_Names.names[]"),
    "generic-alias": (Annotated[_GenericIterable[str], _DEEP], [_NUL], "_Names.names"),
    "typed-dict-holding-an-iterable": (Annotated[_LazyDict, _DEEP], {"b": [_NUL]}, "_Names.names"),
}


@pytest.mark.parametrize("case", _OTHER_UNDER_DEEP.values(), ids=list(_OTHER_UNDER_DEEP))
def test_a_leaf_of_another_kind_is_never_refused_and_a_route_passes_its_nul(case):
    annotation, payload, key = case
    app = _names_app(_model_of(annotation))
    assert _verdicts(request_text_fields(app)) == {key: ("other", False, None)}
    resp = _post(app, payload)
    assert resp.status_code == 200, resp.text
    assert resp.json()["nul"] is True


@pytest.mark.parametrize(
    ("annotation", "payload"),
    [
        (Annotated[deque[str], _DEEP], ["ok", _NUL]),
        (Annotated[list[deque[str]], _DEEP], [["ok"], [_NUL]]),
        (Annotated[dict[str, deque[str]], _DEEP], {"k": ["ok", _NUL]}),
    ],
    ids=["deque", "list-of-deque", "dict-of-deque"],
)
def test_the_deep_refusal_finds_a_nul_inside_a_deque_through_a_route(annotation, payload):
    app = _names_app(_model_of(annotation))
    assert all(f.refused for f in request_text_fields(app).values())
    resp = _post(app, payload)
    assert resp.status_code == 422, resp.text
    assert [(e["type"], e["loc"]) for e in resp.json()["detail"]] == [
        (NUL_TEXT_TYPE, ["body", "names"])
    ]


type _CTAlias = ColumnText


class _LazyNesting(BaseModel):
    optional: Optional[Iterable[ColumnText]] = None  # noqa: UP045
    in_list: list[Iterable[ColumnText]] = []
    holds_list: Iterable[list[column_text(5)]] = ()
    by_key: dict[ColumnText, Iterable[ColumnText]] = {}
    # A generator's send and return types are no request data: no leaf of theirs.
    sent: Generator[ColumnText, dict, Any] = ()
    # Below a lazily validated iterable a mapping, a union, and a type alias keep the
    # leaf unguarded and unbounded.
    holds_dict: Iterable[dict[column_text(5), column_text(5)]] = ()
    holds_optional: Iterable[Optional[column_text(5)]] = ()  # noqa: UP045
    holds_alias: Iterable[_CTAlias] = ()


def test_a_lazily_validated_iterable_anywhere_on_the_path_leaves_its_leaves_unguarded():
    assert _verdicts(_walked(_LazyNesting)) == {
        "_LazyNesting.optional[]": ("str", False, None),
        "_LazyNesting.in_list[][]": ("str", False, None),
        "_LazyNesting.holds_list[][]": ("str", False, None),
        "_LazyNesting.by_key{key}": ("str", True, None),
        "_LazyNesting.by_key{value}[]": ("str", False, None),
        "_LazyNesting.sent[]": ("str", False, None),
        "_LazyNesting.holds_dict[]{key}": ("str", False, None),
        "_LazyNesting.holds_dict[]{value}": ("str", False, None),
        "_LazyNesting.holds_optional[]": ("str", False, None),
        "_LazyNesting.holds_alias[]": ("str", False, None),
    }


class _EagerNesting(BaseModel):
    """The same shapes below an allowlisted collection keep their refusal and bound,
    so the shapes above read unguarded for the lazy iterable alone."""

    holds_dict: list[dict[column_text(5), column_text(5)]] = []
    holds_optional: list[Optional[column_text(5)]] = []  # noqa: UP045
    holds_alias: list[_CTAlias] = []


def test_the_same_shapes_below_an_eagerly_validated_list_keep_their_refusal_and_bound():
    assert _verdicts(_walked(_EagerNesting)) == {
        "_EagerNesting.holds_dict[]{key}": ("str", True, 5),
        "_EagerNesting.holds_dict[]{value}": ("str", True, 5),
        "_EagerNesting.holds_optional[]": ("str", True, 5),
        "_EagerNesting.holds_alias[]": ("str", True, None),
    }


class _Reached(BaseModel):
    label: column_text(5)


class _LazyFirst(BaseModel):
    lazily: Iterable[_Reached] = ()
    eagerly: list[_Reached] = []


class _EagerFirst(BaseModel):
    eagerly: list[_Reached] = []
    lazily: Iterable[_Reached] = ()


class _EagerOnly(BaseModel):
    eagerly: list[_Reached] = []
    also: _Reached | None = None


@pytest.mark.parametrize(
    ("model", "leaf"),
    [
        (_LazyFirst, ("str", False, None)),
        (_EagerFirst, ("str", False, None)),
        (_EagerOnly, ("str", True, 5)),
    ],
    ids=["lazy-first", "eager-first", "eager-only"],
)
def test_a_model_reached_through_a_lazy_iterable_is_unguarded_whichever_path_comes_first(
    model, leaf
):
    assert _verdicts(_walked(model)) == {"_Reached.label": leaf}


class _Tree(BaseModel):
    name: ColumnText
    children: Iterable[_Tree] = ()


def test_a_model_that_holds_itself_through_a_lazily_validated_iterable_ends_the_walk():
    assert {k: f.refused for k, f in _walked(_Tree).items()} == {"_Tree.name": False}
