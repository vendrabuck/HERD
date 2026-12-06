"""herd_common.column_text: the NUL refusal for request text bound for PostgreSQL, the
walk that finds every string leaf of an app's requests, and the classification check
each service's test runs over that walk (issue #1764)."""

from __future__ import annotations

import enum
import uuid
from typing import Annotated, Any, Literal

import pytest
from fastapi import FastAPI, Form, Query, UploadFile
from fastapi.testclient import TestClient
from herd_common.column_text import (
    CANVAS,
    FIXED_SET,
    JSON_COLUMN,
    JSONB_COLUMN,
    NUL_TEXT_MESSAGE,
    NUL_TEXT_TYPE,
    TEXT_COLUMN,
    ColumnText,
    TextField,
    classification_problems,
    refuse_nul,
    refuse_nul_deep,
    request_text_fields,
)
from pydantic import AfterValidator, BaseModel, ValidationError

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


def test_a_leaf_one_route_refuses_and_another_does_not_counts_as_unrefused():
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
        "A.odd": _field("A.odd", True),
        "A.blank": _field("A.blank", True),
    }
    classification = {
        "A.name": (TEXT_COLUMN, "a.name"),
        "A.blob": (JSONB_COLUMN, "a.blob"),
        "A.odd": ("free text", "why"),
        "A.blank": (TEXT_COLUMN, " "),
        "A.gone": (FIXED_SET, "MODES"),
    }
    assert classification_problems(fields, classification) == [
        "classified but not found: A.gone",
        "no NUL refusal guards A.blob, classified 'jsonb column' (a.blob)",
        "no NUL refusal guards A.name, classified 'text column' (a.name)",
        "no reason given: A.blank",
        "unclassified: A.new (POST /x)",
        "unknown class 'free text': A.odd",
    ]
