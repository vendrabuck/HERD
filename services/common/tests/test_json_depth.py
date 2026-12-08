"""herd_common.json_depth: the one depth bound for a caller's JSON object a service
stores, and the one walk that measures it (issue #1842)."""

from __future__ import annotations

import sys
from typing import Annotated, Any

import pytest
from fastapi import APIRouter, Body, Depends, FastAPI
from fastapi.testclient import TestClient
from herd_common.column_text import refuse_nul_deep
from herd_common.json_depth import (
    JSON_OBJECT_MAX_DEPTH,
    JSON_TOO_DEEP_MESSAGE,
    JSON_TOO_DEEP_TYPE,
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
    field_validator,
)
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


def test_the_bound_is_a_quarter_of_what_a_dict_field_serializes():
    """The margin the bound keeps under pydantic-core's serializer (255 levels for a
    `dict` field today), so an object at the bound still serializes when a response
    model carries it a few levels down. A pydantic upgrade that lowers the limit under
    four times the bound fails here."""
    limit = _serializer_limit()
    assert JSON_OBJECT_MAX_DEPTH * 4 <= limit
    _DictField(value=_mixed(JSON_OBJECT_MAX_DEPTH)).model_dump_json()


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


def test_the_walk_finds_nothing_in_an_app_without_object_fields():
    app = FastAPI()

    class _Plain(BaseModel):
        name: str

    @app.post("/plain")
    def plain(body: _Plain) -> None:
        return None

    assert request_object_fields(app) == {}
