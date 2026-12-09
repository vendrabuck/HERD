"""herd_common.json_depth: the one depth bound for a caller's JSON object a service
stores, and the one walk that measures it (issue #1842)."""

from __future__ import annotations

import logging
import sys
import tracemalloc
from typing import Annotated, Any, TypedDict

import pytest
from fastapi import APIRouter, Body, Depends, FastAPI
from fastapi.testclient import TestClient
from herd_common.column_text import refuse_nul_deep
from herd_common.json_depth import (
    JSON_OBJECT_MAX_DEPTH,
    JSON_TOO_DEEP_MESSAGE,
    JSON_TOO_DEEP_TYPE,
    answer_stored_object,
    answerable_object,
    json_too_deep_refusal,
    nested_deeper_than,
    refuse_too_deep,
    request_object_fields,
)
from herd_common.validation_errors import install_validation_errors
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    Field,
    ValidationError,
    create_model,
    field_validator,
)
from pydantic.dataclasses import dataclass as pydantic_dataclass
from pydantic_core import PydanticCustomError


def _arrays(levels: int) -> Any:
    """An array `levels` levels deep holding one number."""
    value: Any = 1
    for _ in range(levels):
        value = [value]
    return value


def _objects(levels: int) -> Any:
    """An object `levels` levels deep, the innermost one empty."""
    value: Any = {}
    for _ in range(levels - 1):
        value = {"k": value}
    return value


def _mixed(levels: int) -> Any:
    """Objects and arrays alternating, `levels` levels deep, the outermost an object."""
    value: Any = "leaf"
    for level in range(levels, 0, -1):
        value = {"k": value} if level % 2 else [value]
    return value


BUILDERS = [_arrays, _objects, _mixed]


@pytest.mark.parametrize("build", BUILDERS, ids=["arrays", "objects", "mixed"])
@pytest.mark.parametrize("limit", [1, 2, 7, JSON_OBJECT_MAX_DEPTH])
def test_a_value_at_the_limit_is_not_deeper_and_one_level_more_is(build, limit):
    assert nested_deeper_than(build(limit), limit) is False
    assert nested_deeper_than(build(limit + 1), limit) is True


def test_a_scalar_is_level_zero_and_an_empty_container_counts_as_a_level():
    for scalar in ("text", 0, 1.5, True, None):
        assert nested_deeper_than(scalar, 0) is False
    assert nested_deeper_than({}, 0) is True
    assert nested_deeper_than([], 0) is True
    assert nested_deeper_than({}, 1) is False
    # An empty object at the bottom of a chain is a level of its own.
    assert nested_deeper_than({"a": [{}]}, 2) is True
    assert nested_deeper_than({"a": [{}]}, 3) is False


def test_the_walk_counts_depth_not_size():
    """A wide value is as deep as its deepest branch, wherever that branch sits."""
    wide = {f"k{i}": [i, {"x": i}] for i in range(5_000)}
    assert nested_deeper_than(wide, 3) is False
    long_list = [0] * 10_000 + [_arrays(10)] + [{"a": 1}] * 10_000
    assert nested_deeper_than(long_list, 11) is False
    assert nested_deeper_than(long_list, 10) is True
    # The deep branch is the last key of the last item.
    wide["last"] = _objects(JSON_OBJECT_MAX_DEPTH)
    assert nested_deeper_than(wide, JSON_OBJECT_MAX_DEPTH + 1) is False
    assert nested_deeper_than(wide, JSON_OBJECT_MAX_DEPTH) is True


def test_a_value_far_past_the_recursion_limit_is_measured_without_recursion():
    levels = sys.getrecursionlimit() * 20
    deep = _mixed(levels)
    assert nested_deeper_than(deep, levels) is False
    assert nested_deeper_than(deep, levels - 1) is True
    with pytest.raises(PydanticCustomError):
        refuse_too_deep(deep)


class _Stored(BaseModel):
    value: Annotated[dict, AfterValidator(refuse_too_deep)]


@pytest.mark.parametrize("build", [_objects, _mixed], ids=["objects", "mixed"])
def test_the_validator_passes_the_bound_and_refuses_one_level_more(build):
    at_bound = build(JSON_OBJECT_MAX_DEPTH)
    assert _Stored(value=at_bound).value == at_bound
    assert refuse_too_deep(at_bound) is at_bound
    with pytest.raises(ValidationError) as caught:
        _Stored(value=build(JSON_OBJECT_MAX_DEPTH + 1))
    assert caught.value.errors(include_url=False, include_input=False) == [
        {"type": JSON_TOO_DEEP_TYPE, "loc": ("value",), "msg": JSON_TOO_DEEP_MESSAGE}
    ]


def test_the_refusal_names_the_bound_and_never_the_value():
    assert JSON_TOO_DEEP_TYPE == "json_too_deep"
    assert JSON_TOO_DEEP_MESSAGE == "Value is nested deeper than 63 levels"
    marker = "do-not-quote-me"
    deep = {marker: _objects(JSON_OBJECT_MAX_DEPTH)}
    with pytest.raises(ValidationError) as caught:
        _Stored(value=deep)
    [error] = caught.value.errors(include_url=False, include_input=False)
    assert marker not in str(error)


def test_a_route_answers_the_one_422_item_the_refusal_body_names():
    app = FastAPI()
    install_validation_errors(app, max_body_bytes=1_000_000)

    @app.put("/stored")
    def store(body: _Stored) -> dict:
        return {"stored": True}

    client = TestClient(app)
    deep = {"value": _arrays(JSON_OBJECT_MAX_DEPTH)}
    resp = client.put("/stored", json={"value": deep})
    assert resp.status_code == 422
    assert resp.json() == json_too_deep_refusal("body", "value")
    assert json_too_deep_refusal("body", "value") == {
        "detail": [
            {
                "type": "json_too_deep",
                "loc": ["body", "value"],
                "msg": "Value is nested deeper than 63 levels",
            }
        ]
    }
    assert client.put("/stored", json={"value": _objects(JSON_OBJECT_MAX_DEPTH)}).json() == {
        "stored": True
    }


class _DictField(BaseModel):
    value: dict


def _serializer_limit() -> int:
    """The deepest object a pydantic `dict` field serializes to JSON, measured."""
    low, high = 1, 4_096
    while low < high:
        middle = (low + high + 1) // 2
        try:
            _DictField(value=_objects(middle)).model_dump_json()
        except ValueError:
            high = middle - 1
        else:
            low = middle
    return low


def test_the_bound_leaves_three_times_its_depth_under_what_a_dict_field_serializes():
    """Guards the margin the bound keeps under pydantic-core's serializer: a response
    model carries a stored object a few levels down (a list of devices inside a page,
    for example), so an object at the bound must still serialize there. The limit is
    measured, not assumed (255 levels for a `dict` field at the pinned pydantic), and
    must hold at least three times the bound, the margin inventory's response test
    asks of each of its response models; a pydantic upgrade that lowers it under that
    fails here."""
    limit = _serializer_limit()
    assert JSON_OBJECT_MAX_DEPTH * 3 <= limit
    _DictField(value=_mixed(JSON_OBJECT_MAX_DEPTH)).model_dump_json()


# The read rule for a stored object deeper than the bound ---------------------------


def test_an_object_within_the_bound_is_answered_as_the_same_object():
    for value in ({}, {"a": 1}, _objects(JSON_OBJECT_MAX_DEPTH), {"a": _mixed(62)}):
        answer, withheld = answerable_object(value)
        assert (answer is value, withheld) == (True, 0)


@pytest.mark.parametrize("build", BUILDERS, ids=["arrays", "objects", "mixed"])
def test_only_the_keys_that_make_the_object_too_deep_are_left_out(build):
    """A key's value is kept exactly when the object holding only that key is within
    the bound: at the bound kept, one level more left out, whatever the shape; every
    other key is answered as stored, in the stored order, and the stored object is not
    changed."""
    at_bound = build(JSON_OBJECT_MAX_DEPTH - 1)
    past = build(JSON_OBJECT_MAX_DEPTH)
    assert nested_deeper_than({"k": at_bound}, JSON_OBJECT_MAX_DEPTH) is False
    assert nested_deeper_than({"k": past}, JSON_OBJECT_MAX_DEPTH) is True
    stored = {"first": 1, "past": past, "at": at_bound, "far": build(400), "last": "x"}
    before = repr(stored)
    answer, withheld = answerable_object(stored)
    assert answer == {"first": 1, "at": at_bound, "last": "x"}
    assert list(answer) == ["first", "at", "last"]
    assert withheld == 2
    assert repr(stored) == before
    assert not nested_deeper_than(answer, JSON_OBJECT_MAX_DEPTH)


def test_an_object_whose_every_key_is_too_deep_is_answered_empty():
    answer, withheld = answerable_object({"a": _arrays(70), "b": _objects(300)})
    assert (answer, withheld) == ({}, 2)


def test_a_stored_value_that_is_not_an_object_is_answered_whole_or_empty():
    """No route stores one, but a `json` column holds any value: within the bound it
    is answered as it is, deeper it is answered as `{}` counted once."""
    shallow = [1, [2]]
    assert answerable_object(shallow) == (shallow, 0)
    assert answerable_object("text") == ("text", 0)
    assert answerable_object(None) == (None, 0)
    assert answerable_object(_arrays(JSON_OBJECT_MAX_DEPTH + 1)) == ({}, 1)


def test_a_value_far_past_the_recursion_limit_is_answered_without_recursion():
    levels = sys.getrecursionlimit() * 20
    answer, withheld = answerable_object({"ok": 1, "deep": _mixed(levels)})
    assert (answer, withheld) == ({"ok": 1}, 1)


_ANSWER_LOGGER = logging.getLogger("test.answer_stored_object")
_ROW_EXTRA = {"action": "thing_withheld", "thing_id": "t-1"}


def test_a_stored_object_within_the_bound_is_answered_whole_with_no_warning(caplog):
    caplog.set_level(logging.DEBUG)
    for value in ({}, {"a": 1}, _objects(JSON_OBJECT_MAX_DEPTH)):
        answer, withheld = answer_stored_object(
            value, logger=_ANSWER_LOGGER, row="Thing t-1 has a stored v", extra=_ROW_EXTRA
        )
        assert (answer is value, withheld) == (True, False)
    assert caplog.records == []


@pytest.mark.parametrize("levels", [JSON_OBJECT_MAX_DEPTH + 1, 300, 2000])
def test_a_stored_object_past_the_bound_is_answered_withheld_with_one_warning(caplog, levels):
    """The answer is `answerable_object`'s, the flag true, and one WARNING in the fixed
    words naming the row, with the extras given and nothing of the value: one for the
    answer, never one per key left out (two keys nest past the bound here)."""
    caplog.set_level(logging.DEBUG)
    stored = {"ok": 1, "deep": _mixed(levels - 1), "deeper": _mixed(levels)}
    answer, withheld = answer_stored_object(
        stored, logger=_ANSWER_LOGGER, row="Thing t-1 has a stored v", extra=_ROW_EXTRA
    )
    assert (answer, withheld) == ({"ok": 1}, True)
    assert [(r.name, r.levelno, r.getMessage(), r.action, r.thing_id) for r in caplog.records] == [
        (
            "test.answer_stored_object",
            logging.WARNING,
            "Thing t-1 has a stored v nested deeper than 63 levels; answered without the "
            "keys that nest past it",
            "thing_withheld",
            "t-1",
        )
    ]
    assert "leaf" not in repr(vars(caplog.records[0]))


def test_the_walk_puts_no_scalar_on_its_stack():
    """Only objects and arrays go on the walk's stack, so a wide value of scalars is
    judged in memory that does not grow with the number of scalars: a stack entry per
    scalar would hold about 13 MB at the peak for these 200,000 (a tuple each, and the
    list holding them); the walk allocates well under 1 MB."""
    value = {"k": list(range(200_000)), "j": [{"a": "x"}]}
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        assert nested_deeper_than(value, 3) is False
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 1_000_000


# The walk that names every request field holding a JSON object ----------------------

_Bounded = Annotated[dict[str, Any], AfterValidator(refuse_too_deep)]


class _Inner(BaseModel):
    bounded: _Bounded = {}
    loose: dict = {}


class _Outer(BaseModel):
    bounded: _Bounded
    optional_bounded: _Bounded | None = None
    optional_loose: dict[str, Any] | None = None
    guarded_union: Annotated[dict | list[dict], AfterValidator(refuse_too_deep)] = {}
    loose_list: list[dict[str, Any]] = []
    bounded_list: list[_Bounded] = []
    other_validator: Annotated[dict, AfterValidator(refuse_nul_deep)] = {}
    before_validator: Annotated[dict, BeforeValidator(refuse_too_deep)] = {}
    by_field_info: dict = Field(default={})
    inner: list[_Inner] = []
    text: str = ""
    numbers: list[int] = []

    @field_validator("by_field_info")
    @classmethod
    def _in_a_field_validator(cls, value: dict) -> dict:
        return refuse_too_deep(value)


class _DependencyBody(BaseModel):
    loose: dict


def _dependency(body: _DependencyBody = Body(...)) -> None:
    return None


def test_the_walk_names_every_object_field_and_whether_the_bound_guards_it():
    """Every shape that admits an object is found, through an included router, a
    dependency, and a model nested in a list; only an `AfterValidator(refuse_too_deep)`
    on an `Annotated` around the object counts as a guard."""
    app = FastAPI()
    router = APIRouter(prefix="/r")

    @router.post("/outer")
    def outer(body: _Outer, _: None = Depends(_dependency)) -> None:
        return None

    app.include_router(router)
    assert request_object_fields(app) == {
        "_Outer.bounded": True,
        "_Outer.optional_bounded": True,
        "_Outer.optional_loose": False,
        "_Outer.guarded_union": True,
        "_Outer.loose_list": False,
        "_Outer.bounded_list": True,
        "_Outer.other_validator": False,
        "_Outer.before_validator": False,
        "_Outer.by_field_info": False,
        "_Inner.bounded": True,
        "_Inner.loose": False,
        "_DependencyBody.loose": False,
    }


class _Typed(TypedDict):
    name: str


@pydantic_dataclass
class _PydanticDataclass:
    name: str


def _guarded(annotation: Any) -> Any:
    return Annotated[annotation, AfterValidator(refuse_too_deep)]


# Each annotation that admits a JSON object without naming a dict: the walk must report
# it unguarded, and guarded once the bound sits on an Annotated around it.
_LOOSE_SHAPES = {
    "any": Any,
    "object": object,
    "list_any": list[Any],
    "bare_list": list,
    "bare_tuple": tuple,
    "optional_any": Any | None,
    "typed_dict": _Typed,
    "pydantic_dataclass": _PydanticDataclass,
}


@pytest.mark.parametrize("shape", list(_LOOSE_SHAPES))
def test_a_field_that_admits_an_object_without_naming_a_dict_fails_closed(shape):
    """`Any`, `object`, `list[Any]`, a bare sequence, a TypedDict, and a pydantic
    dataclass each admit a JSON object, so each is reported as an object field, not
    guarded unless the bound is on it."""
    annotation = _LOOSE_SHAPES[shape]
    loose = create_model("_Loose", value=(annotation, None))
    guarded = create_model("_Guarded", value=(_guarded(annotation), None))
    app = FastAPI()
    # This module's annotations are strings (`from __future__ import annotations`), so
    # each route's body model is set as an object FastAPI reads directly.
    for path, model in (("/loose", loose), ("/guarded", guarded)):

        def endpoint(body) -> None:
            return None

        endpoint.__annotations__ = {"body": model, "return": None}
        app.post(path)(endpoint)

    assert request_object_fields(app) == {"_Loose.value": False, "_Guarded.value": True}


def test_the_walk_finds_nothing_in_an_app_without_object_fields():
    app = FastAPI()

    class _Plain(BaseModel):
        name: str

    @app.post("/plain")
    def plain(body: _Plain) -> None:
        return None

    assert request_object_fields(app) == {}
