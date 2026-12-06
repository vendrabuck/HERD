"""herd_common.column_text: the NUL refusal for request text bound for PostgreSQL, the
walk that finds every string leaf of an app's requests, and the classification check
each service's test runs over that walk (issue #1764)."""

from __future__ import annotations

import enum
import uuid
from collections import deque
from collections.abc import Sequence
from typing import Annotated, Any, Literal, Optional, Union

import pytest
from fastapi import Body, Depends, FastAPI, Form, Path, Query, UploadFile
from fastapi.testclient import TestClient
from herd_common.column_text import (
    CANVAS,
    FIXED_SET,
    JSON_COLUMN,
    JSONB_COLUMN,
    NUL_TEXT_MESSAGE,
    NUL_TEXT_TYPE,
    TEXT_COLUMN,
    THROUGH_A_DRIVER,
    ColumnText,
    TextField,
    classification_problems,
    nul_text_refusal,
    refuse_nul,
    refuse_nul_deep,
    request_text_fields,
)
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    PlainSerializer,
    PlainValidator,
    ValidationError,
)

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
    ],
    ids=["string", "value", "key", "nested-list", "nested-key"],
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
    return value


class _OwnCopyBody(BaseModel):
    text: Annotated[str, AfterValidator(_own_copy)]


def test_an_extra_refuser_counts_as_a_refusal():
    app = FastAPI()

    @app.post("/x")
    def x(body: _OwnCopyBody) -> dict:
        return {}

    assert not request_text_fields(app)["_OwnCopyBody.text"].refused
    assert request_text_fields(app, refusers=[_own_copy])["_OwnCopyBody.text"].refused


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


# The classification check --------------------------------------------------------------


def _field(key: str, refused: bool) -> TextField:
    return TextField(key=key, kind="str", refused=refused, routes=("POST /x",))


def test_a_complete_honest_classification_has_no_problems():
    fields = {
        "A.name": _field("A.name", True),
        "A.blob": _field("A.blob", True),
        "A.mode": _field("A.mode", False),
        "A.canvas": _field("A.canvas", False),
        "A.data": _field("A.data", False),
    }
    classification = {
        "A.name": (TEXT_COLUMN, "a.name"),
        "A.blob": (JSONB_COLUMN, "a.blob"),
        "A.mode": (FIXED_SET, "MODES"),
        "A.canvas": (CANVAS, "canvas check"),
        "A.data": (JSON_COLUMN, "a.data"),
    }
    assert classification_problems(fields, classification) == []


def test_every_kind_of_problem_names_the_key():
    fields = {
        "A.new": _field("A.new", False),
        "A.name": _field("A.name", False),
        "A.blob": _field("A.blob", False),
        "A.drv": _field("A.drv", False),
        "A.odd": _field("A.odd", True),
        "A.blank": _field("A.blank", True),
    }
    classification = {
        "A.name": (TEXT_COLUMN, "a.name"),
        "A.blob": (JSONB_COLUMN, "a.blob"),
        "A.drv": (THROUGH_A_DRIVER, "run kwargs"),
        "A.odd": ("free text", "why"),
        "A.blank": (TEXT_COLUMN, " "),
        "A.gone": (FIXED_SET, "MODES"),
    }
    classes = (
        "the classes are 'canvas', 'encrypted or hashed', 'file', 'fixed set', "
        "'json column', 'jsonb column', 'not stored', 'own rule', "
        "'reaches a text column through a driver', 'text column'"
    )
    to_refuse = (
        "a leaf of class 'jsonb column', 'reaches a text column through a driver', "
        "'text column' is refused by the ColumnText type when it is a str, by "
        "AfterValidator(refuse_nul_deep) when it is any other type"
    )
    assert classification_problems(fields, classification) == [
        "classified but not found: A.gone",
        f"no NUL refusal guards A.blob, classified 'jsonb column' (a.blob): {to_refuse}",
        f"no NUL refusal guards A.drv, classified {THROUGH_A_DRIVER!r} (run kwargs): {to_refuse}",
        f"no NUL refusal guards A.name, classified 'text column' (a.name): {to_refuse}",
        "no reason given: A.blank",
        "unclassified: A.new (POST /x): add it to CLASSIFICATION in the service's "
        f"tests/test_request_text_nul.py as (class, reason); {classes}; {to_refuse}",
        f"unknown class 'free text': A.odd: {classes}",
    ]
